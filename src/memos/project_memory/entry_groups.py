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
                batch.get("joins", {}).get(key),
                batch.get("joined_replays", {}).get(key),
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
        # A concurrent delivery can create an objection outside the ranked candidates.
        from .decision_status import _redelivered_ids

        refreshed = selected + _redelivered_ids(cur, space, batch["rows"])
        batch.update(guard=guard, dirty=dirty, refreshed=refreshed)


def _overwrite_edge(batch: dict, incoming: list[str]) -> dict | None:
    from .decision_status import ACTIVE

    if len(incoming) != 1:
        return None
    key = incoming[0]
    action = batch["updates"].get(key, {})
    if action.get("write_type") != "overwrite" or key in batch["snapshot"]:
        return None
    if key in batch.get("queued", {}):
        return batch["queued"][key]
    row = batch["rows"][key]
    parents = (
        row["extra"].get("supersedes", []) if action["status"] == ACTIVE else [action["target_id"]]
    )
    original = [k for k in parents if k in batch["snapshot"] and batch["snapshot"][k][0] == ACTIVE]
    if len(original) != 1:
        return None
    return {"key": key, "source": original[0], "action": action}


def _overwrite(
    cur: Any, space: str, batch: dict, incoming: list[str], group: set[str], ids: dict, scoped: dict
) -> set[str] | None:
    """Rebind an independent overwrite to the current parent under the Space gate.

    Keep the normal evidence, idempotency, history and ranking checks in apply_status.
    Compound edits and unresolved splits still require the original dependency fence.
    """
    from .decision_status import ACTIVE, ARCHIVED, CONFLICT, _read, _snapshot, apply_status
    from .types import time_key

    edge = _overwrite_edge(batch, incoming)
    if not edge:
        return None
    source, key, action = edge["source"], edge["key"], edge["action"]
    row = batch["rows"][key]
    # History rows all point directly to the live version, including after repeated swaps.
    previous = _read(cur, space, [source, key], lock=True, selected=[])
    if len(previous) != 1 or previous[0]["id"] != source:
        return None
    root = previous[0]["parent_decision_id"] or source
    if "decision:" + root in batch.get("busy_entries", ()):
        return None
    cur.execute(sql.DECISION_FAMILIES, (space, [root], [root]))
    family = [r["id"] for r in cur.fetchall()]
    prior = _read(cur, space, family, lock=True, selected=[])
    current = next((r for r in prior if r["id"] == root and r["status"] == ACTIVE), None)
    if not current:
        return None
    updates = {key: dict(action)}
    row = {**row, "extra": dict(row["extra"])}
    row["extra"].pop("supersedes", None)
    if time_key(row["chat_time"]) >= time_key(current["chat_time"]):
        updates[key].update(status=ACTIVE, target_id=None)
        updates[root] = {"status": ARCHIVED, "reason": action["reason"], "target_id": key}
        row["extra"]["supersedes"] = [root]
        for r in prior:
            if r["status"] == CONFLICT:
                # Preserve concurrent objections. Only resolve an explicitly judged one.
                judged = batch["updates"].get(r["id"], {})
                resolved = (
                    judged.get("status") == ARCHIVED
                    and judged.get("target_id") == key
                    and r["id"] in group
                )
                updates[r["id"]] = {
                    "status": ARCHIVED if resolved else CONFLICT,
                    "reason": judged.get("reason", "Pending objection"),
                    "target_id": key,
                }
    else:
        updates[key].update(status=ARCHIVED, target_id=root)
    part = {"rows": {key: row}, "snapshot": _snapshot(prior), "updates": updates}
    return apply_status(cur, space, part, ids, scoped, validated=prior)


def apply_groups(
    cur: Any, space: str, batch: dict, ids: dict, scoped: dict, failures: list[dict]
) -> set[str]:
    from .decision_status import _read, _snapshot, apply_status

    rows, snapshot = batch["rows"], batch["snapshot"]
    selected = None
    dirty = set(batch.get("dirty", ())) | set(batch.get("queued", {}))
    if "guard" in batch:
        if status_guard(cur, space, list(rows)) != batch["guard"]:
            # Another commit after the last read. No query or model work under the lock.
            dirty.update(rows.keys() - snapshot.keys())
        selected = list(snapshot) + batch.get("refreshed", [])
    from .decision_join import joined_replays, objection_replays

    replays = batch.get("joined_replays", {})
    actual = joined_replays(cur, space, rows)
    prior = _read(cur, space, list(rows) + list(replays.values()), lock=True, selected=selected)
    actual = {**objection_replays(rows, prior), **actual}
    dirty.update(key for key in rows if replays.get(key) != actual.get(key))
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
    destinations = {**replays, **batch.get("joins", {})}
    for group in decision_groups(batch):
        incoming = sorted(group.intersection(rows))
        busy = any("decision:" + k in batch.get("busy_entries", ()) for k in group)
        if busy or not group.isdisjoint(dirty):
            if not busy and not set(incoming).intersection(actual):
                applied = _overwrite(cur, space, batch, incoming, group, ids, scoped)
                if applied is not None:
                    affected.update(applied)
                    continue
            edge = _overwrite_edge(batch, incoming)
            failures.append(
                {
                    "entry_type": "decision",
                    **({"overwrite": edge} if edge else {}),
                    # Draft receipts point to the root of a confirmation.
                    "entry_ids": sorted({destinations.get(key, key) for key in incoming}),
                    "reason": "version_conflict",
                    "roots": sorted(
                        {edge["source"]}
                        if edge
                        else {snapshot[k][1] or k for k in group.intersection(snapshot)}
                        or {current[k][1] or k for k in changed if k in current}
                        or incoming
                    ),
                }
            )
            continue
        part = {
            field: {k: v for k, v in batch.get(field, {}).items() if k in group}
            for field in ("rows", "snapshot", "updates", "retained", "joins", "joined_replays")
        }
        cur.execute(sql.savepoint("decision_group"))
        affected.update(
            apply_status(
                cur, space, part, ids, scoped, validated=[r for r in prior if r["id"] in group]
            )
        )
        cur.execute(sql.release("decision_group"))
    return affected


def _new_candidates(edits: list[dict], committed: dict, operations: dict) -> dict[str, set[str]]:
    """Recheck overlapping assigned cards, including multi-Topic Experience inserts."""
    seen = {
        r["id"]
        for e in edits
        for field in ("experiences", "decisions")
        for r in (e.get("basis") or {}).get(field, [])
    }
    hits = {}

    def keys(item, field):
        if field == "decisions":
            return {item["content"].casefold().strip()} if item.get("content") else set()
        card = item.get("card", {})
        return {
            (k, str(card[k]).strip().casefold()) for k in ("problem", "apply_steps") if card.get(k)
        }

    for edit in edits:
        topic = edit["topic"]
        for field in ("experiences", "decisions"):
            for item in topic.get(field, []):
                if item["id"] not in operations:
                    continue
                signature = keys(item, field)
                for tid in item.get("topic_ids") or [topic["id"]]:
                    for row in committed.get(tid, {}).get(field, []):
                        if (
                            row["id"] not in seen
                            and not row.get("archived")
                            and not signature.isdisjoint(keys(row, field))
                        ):
                            hits.setdefault(item["id"], set()).add(row["id"])
    return hits


def fence_lanes(
    cur: Any, changes: dict, edits: list[dict], updates: list, committed: dict | None = None
) -> list[dict]:
    """Lock all targets in order. Reject the full component before any of its writes.

    Stable inserts and deletes participate in the same fence as overwrites. A
    deleted update target must never fall through to the writer's insert branch.
    """
    bases = {edit["topic"]["id"]: edit.get("basis") or {} for edit in edits}
    operations = {}
    unsafe = set()
    fields = {"decisions": "decision", "experiences": "experience", "timeline": "timeline"}
    for update in updates:
        tid = update.topic_id
        baseline = {
            row["id"]: (kind, row)
            for field, kind in fields.items()
            for row in bases[tid].get(field, [])
        }
        for key in [
            *[e.id for e in update.upsert_entries if e.id and e.entry_type != "timeline"],
            *update.delete_entry_ids,
        ]:
            if key in operations:
                unsafe.add(key)
            operations[key] = (tid, baseline.get(key))
    if not operations:
        return []
    candidates = _new_candidates(edits, committed or {}, operations)
    unsafe.update(candidates)
    cur.execute(sql.LOCK_ENTRY_DEPENDENCIES, (sorted(operations),))
    held = {r["id"]: r for r in cur.fetchall()}
    for key, (tid, expected) in operations.items():
        row = held.get(key)
        if expected and f"{expected[0]}:{key}" in changes.get("busy_entries", ()):
            unsafe.add(key)
        if expected is None:
            if row:
                unsafe.add(key)
            continue
        kind, item = expected
        if (
            not row
            or row["space_id"] != changes["space_id"]
            or row["entry_type"] != kind
            or row["version"] != item.get("row_version", 1)
            or row["status"] != int(bool(item.get("archived")))
            or tid not in row["topic_ids"]
            or (item.get("topic_ids") and set(item["topic_ids"]) != set(row["topic_ids"]))
        ):
            unsafe.add(key)
    if not unsafe:
        return []
    edges = [[key] for key in operations]
    for item in changes.get("draft_entries", {}).values():
        if item["kind"] == "experience":
            edges.append(item["entries"])
        elif item["kind"] == "decision":
            edges.extend(item.get("owners", {}).values() or [item["entries"]])
    failures = []
    for group in components(edges):
        if group.isdisjoint(unsafe):
            continue
        roots = sorted(group & unsafe)
        tid, expected = operations[roots[0]]
        new_targets = {k for op in group for k in candidates.get(op, ())}
        if new_targets:
            for item in changes.get("draft_entries", {}).values():
                if not group.isdisjoint(item["entries"]):
                    item["refresh_candidates"] = True
        failures.append(
            {
                "entry_ids": sorted(group),
                "reason": "version_conflict",
                "entry_type": expected[0]
                if expected
                else next(
                    (e.entry_type for u in updates for e in u.upsert_entries if e.id in group),
                    "entry",
                ),
                "topic_id": tid,
                "roots": sorted(new_targets) or roots,
                "required": sorted(k for k in group if k in operations and operations[k][1]),
            }
        )
        unsafe.update(group)
    for update in updates:
        update.upsert_entries = [e for e in update.upsert_entries if e.id not in unsafe]
        update.delete_entry_ids = [k for k in update.delete_entry_ids if k not in unsafe]
    return failures
