"""In-memory dependency components for entry commits. No provider calls under locks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Iterable, Iterator

from memos.project_dbs import sql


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
            ]
        )
    edges.extend([key, value[1]] for key, value in batch["snapshot"].items() if value[0] == 2)
    edges.extend([key, value.get("target_id")] for key, value in batch["updates"].items())
    for key, value in batch.get("retained", {}).items():
        edges.append([key, value["old_id"], *value["replaced_by"]])
    for group in components(edges):
        if not group.isdisjoint(batch["rows"]):
            yield group


def refresh_candidates(store: Any, changes: dict) -> None:
    """Upgrade pre-deployment batches without repeating unrelated candidate retrieval."""
    if batch := changes.get("decision_batch"):
        batch["grouped"] = True


def apply_groups(
    cur: Any, space: str, batch: dict, ids: dict, scoped: dict, failures: list[dict]
) -> set[str]:
    from .decision_join import (
        apply_existing_joins,
        defer_new_objection_joins,
        joined_replays,
        objection_replays,
    )
    from .decision_rules import apply_rules
    from .decision_status import _read, _snapshot, apply_status
    from .decision_targets import modify_failure

    receipts = batch.setdefault("join_results", {})
    batch, affected = apply_existing_joins(cur, space, batch, ids, scoped)
    rows, snapshot = batch["rows"], batch["snapshot"]
    if not rows:
        return affected
    groups = list(decision_groups(batch))
    targets = {key for group in groups for key in group if key in snapshot or key in rows}
    targets.update(edge["source"] for edge in batch.get("queued", {}).values())
    prior = _read(cur, space, sorted(targets), lock=True, selected=[])
    current = _snapshot(prior)
    actual = {**objection_replays(rows, prior), **joined_replays(cur, space, rows)}
    replays = batch.get("joined_replays", {})
    for group in groups:
        incoming = sorted(group.intersection(rows))
        blocked = set()
        for key in incoming:
            if key in replays and key not in actual:
                # A user may already have settled a replayed objection. Do not
                # revive it or turn that settlement into an amendment retry.
                receipts[rows[key]["draft_id"]] = []
                blocked.add(key)
            elif key not in actual and key not in current:
                failure = modify_failure(cur, space, batch, key, current)
                if failure:
                    failures.append(failure)
                    blocked.add(key)
        if blocked:
            group -= blocked
            incoming = [key for key in incoming if key not in blocked]
            if not incoming:
                continue
        part = {
            field: {k: v for k, v in batch.get(field, {}).items() if k in group}
            for field in ("rows", "snapshot", "updates", "retained", "joins")
        }
        part["joined_replays"] = {k: actual[k] for k in incoming if k in actual}
        # Only an amendment touches a queue. Remove the blocked amendment's
        # retirement edge while leaving independent draft actions untouched.
        part["updates"] = {
            k: v
            for k, v in part["updates"].items()
            if v.get("target_id") not in blocked and k not in actual
        }
        for key in incoming:
            if key in actual:
                receipts[rows[key]["draft_id"]] = [actual[key]]
        locked = {r["id"]: r for r in prior if r["id"] in group}
        locked = apply_rules(cur, space, part, locked)
        deferred = defer_new_objection_joins(part, batch)
        affected.update(
            apply_status(cur, space, part, ids, scoped, validated=list(locked.values()))
        )
        if deferred:
            _, joined = apply_existing_joins(cur, space, deferred, ids, scoped)
            affected.update(joined)
    return affected


def fence_lanes(
    cur: Any, changes: dict, edits: list[dict], updates: list, committed: dict | None = None
) -> list[dict]:
    """Lock targets in order. Native Experience operations have independent fences.

    Older snapshots without action metadata still need the whole-row safety check.
    """
    from .experience_commit import fence_experiences
    from .experience_scope import source_ids

    del committed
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
    cur.execute(sql.LOCK_ENTRY_DEPENDENCIES, (sorted(operations.keys() | source_ids(changes)),))
    held = {r["id"]: r for r in cur.fetchall()}
    managed, failures = fence_experiences(cur, changes, held, operations, updates)
    for key, (tid, expected) in operations.items():
        if key in managed:
            continue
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
        return failures
    edges = [[key] for key in operations]
    for item in changes.get("draft_entries", {}).values():
        if item["kind"] == "experience" and not item.get("experience_actions"):
            edges.append(item["entries"])
        elif item["kind"] == "decision":
            edges.extend(item.get("owners", {}).values() or [item["entries"]])
    for group in components(edges):
        if group.isdisjoint(unsafe):
            continue
        roots = sorted(group & unsafe)
        tid, expected = operations[roots[0]]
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
                "roots": roots,
                "required": sorted(k for k in group if k in operations and operations[k][1]),
            }
        )
        unsafe.update(group)
    for update in updates:
        update.upsert_entries = [e for e in update.upsert_entries if e.id not in unsafe]
        update.delete_entry_ids = [k for k in update.delete_entry_ids if k not in unsafe]
    return failures
