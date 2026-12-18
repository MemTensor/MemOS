"""In-memory dependency components for entry commits. No provider calls under locks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

from memos.project_dbs import sql

from .decision_recall import retrieve, retrieve_candidates, status_guard


def components(edges: Iterable[Iterable[str]]) -> Iterator[set[str]]:
    owners: dict[str, set[str]] = {}
    for edge in edges:
        group: set[str] = set()
        for key in edge:
            if not key:
                continue
            other = owners.get(key, {key})
            if other is group:
                continue
            if len(other) > len(group):
                group, other = other, group
            group.update(other)
            for item in other:
                owners[item] = group
            owners[key] = group
    seen = set()
    for key, group in owners.items():
        if key not in seen:
            yield group
            seen.update(group)


def decision_groups(batch: dict) -> Iterator[set[str]]:
    edges = []
    for key, row in batch["rows"].items():
        extra = row["extra"]
        edges.append(
            [
                key,
                extra.get("scope_from"),
                *extra.get("supersedes", []),
                *batch.get("matches", {}).get(key, []),
            ]
        )
    edges.extend([key, value[1]] for key, value in batch["snapshot"].items())
    edges.extend([key, value.get("target_id")] for key, value in batch["updates"].items())
    for key, value in batch.get("retained", {}).items():
        edges.append([key, value["old_id"], *value["replaced_by"]])
    for group in components(edges):
        if not group.isdisjoint(batch["rows"]):
            yield group


def refresh_candidates(store: Any, changes: dict) -> None:
    """A changed Space is a hint. Re-run retrieval on the exact original queries."""
    batch = changes.get("decision_batch")
    if not batch:
        return
    batch["grouped"] = True
    if "guard" not in batch:
        return
    space = changes["space_id"]
    with store.transaction(readonly=True) as cur:
        cur.execute(sql.REPEATABLE_READ)
        guard = status_guard(cur, space, list(batch["rows"]))
        if guard == batch["guard"]:
            return
        args = (cur, store.text_search_config, space, batch["queries"], batch["limit"], guard)
        if batch["candidates"] is None:
            selected, _ = retrieve(*args)
            dirty = set(batch["rows"]) if set(selected) != set(batch["selection"]) else set()
        else:
            selected, _, candidates = retrieve_candidates(*args)
            dirty = {
                key for key in batch["rows"] if batch["candidates"].get(key) != candidates.get(key)
            }
        batch.update(guard=guard, dirty=dirty, refreshed=selected)


def apply_groups(
    cur: Any, space: str, batch: dict, ids: dict, scoped: dict, failures: list[dict]
) -> set[str]:
    from .decision_status import _read, _snapshot, apply_status

    rows, snapshot = batch["rows"], batch["snapshot"]
    selected = None
    dirty = set(batch.get("dirty", ()))
    if "guard" in batch:
        if status_guard(cur, space, list(rows)) != batch["guard"]:
            # Another commit after the last read. No query or model work under the lock.
            dirty.update(rows.keys() - snapshot.keys())
        selected = list(snapshot) + batch.get("refreshed", [])
    prior = _read(cur, space, list(rows), lock=True, selected=selected)
    current = _snapshot(prior)
    changed = {k for k in snapshot.keys() | current.keys() if snapshot.get(k) != current.get(k)}
    changed.update(
        r["id"]
        for r in prior
        if r["id"] in batch.get("membership", {})
        and sorted(r.get("topic_ids") or []) != batch["membership"][r["id"]]
    )
    for key in changed:
        for state in (snapshot.get(key), current.get(key)):
            if state and state[1]:
                dirty.add(state[1])
    if selected is None and current.keys() - snapshot.keys():
        dirty.update(rows.keys() - snapshot.keys())
    dirty.update(changed)
    for key, roots in (batch.get("candidates") or {}).items():
        if not dirty.isdisjoint(roots):
            dirty.add(key)
    if not batch.get("screened") and changed and not batch.get("candidates"):
        dirty.update(rows.keys() - snapshot.keys())
    affected = set()
    for group in decision_groups(batch):
        incoming = sorted(group.intersection(rows))
        if not group.isdisjoint(dirty):
            failures.append(
                {
                    "entry_type": "decision",
                    "entry_ids": incoming,
                    "reason": "version_conflict",
                    "roots": sorted(
                        {snapshot[k][1] or k for k in group.intersection(snapshot)}
                        or {current[k][1] or k for k in changed if k in current}
                        or incoming
                    ),
                }
            )
            continue
        part = {
            field: {k: v for k, v in batch.get(field, {}).items() if k in group}
            for field in ("rows", "snapshot", "updates", "retained")
        }
        cur.execute(sql.savepoint("decision_group"))
        affected.update(
            apply_status(
                cur, space, part, ids, scoped, validated=[r for r in prior if r["id"] in group]
            )
        )
        cur.execute(sql.release("decision_group"))
    return affected
