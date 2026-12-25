"""Build the final active/history graph from locked Decision rows, never from recall order."""

from __future__ import annotations

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import EntryStatus

from .decision_targets import at_or_after, historical_edits, lineage


def _heads(cur: Any, space: str, roots: set[str]) -> dict:
    from .decision_status import _read

    if not roots:
        return {}
    cur.execute(sql.DECISION_FAMILIES, (space, sorted(roots), sorted(roots)))
    family = [r["id"] for r in cur.fetchall()]
    return {r["id"]: r for r in _read(cur, space, family, lock=True, selected=[])}


def _scoped_heads(cur: Any, space: str, sources: list[dict], topics: list[str]) -> set[str]:
    """A shared predecessor may still be active in other Topics after a split."""
    if not topics:
        return {r["parent_decision_id"] or r["id"] for r in sources}
    chain = lineage(cur, space, [r["id"] for r in sources])
    roots = set()
    for source in sources:
        for topic in topics:
            head = source["id"]
            seen = set()
            while head in chain and head not in seen:
                seen.add(head)
                row = chain[head]
                successor = (row.get("topic_successors") or {}).get(topic) or row["successor"]
                if not successor:
                    break
                head = successor
            roots.add(head)
    return roots


def _overwrite(cur: Any, space: str, part: dict, key: str, prior: dict) -> dict:
    """Flatten live families including roots replaced since the model call."""
    action = part["updates"][key]
    row = part["rows"][key]
    previous = row["extra"].get("supersedes", []) or [action.get("target_id")]
    sources = [prior[p] for p in previous if p in prior and prior[p]["status"] != 2]
    roots = _scoped_heads(
        cur, space, sources, action.get("target_topic_ids") or row.get("topic_ids", [])
    )
    family = _heads(cur, space, roots)
    winner = row
    for root in sorted(roots):
        if root in family and not at_or_after(winner, family[root]):
            winner = family[root]
    head = winner["id"]
    archived = sorted(roots - {head})
    updates = {
        key: {
            **action,
            "status": 0 if head == key else 1,
            "target_id": None if head == key else head,
        },
        **{root: {"status": 1, "target_id": head, "reason": action["reason"]} for root in archived},
    }
    for r in family.values():
        if r["status"] == 2:
            judged = part["updates"].get(r["id"], {})
            if judged.get("status") == 1 and judged.get("target_id") == key:
                updates[r["id"]] = judged
    part["updates"] = updates
    extra = dict(row["extra"])
    if head == key:
        extra["supersedes"] = archived
    else:
        extra.pop("supersedes", None)
    part["rows"][key] = {**row, "extra": extra}
    return family


def apply_rules(cur: Any, space: str, part: dict, prior: dict) -> dict:
    """Preserve each objection on the version considered by the judge."""
    from .decision_status import _snapshot

    updates = part["updates"]
    incoming = list(part["rows"])
    historical = historical_edits(part, list(prior.values()), incoming)
    if historical:
        part["historical"] = historical
    for key in incoming:
        action = updates.get(key, {})
        if key in prior or key in historical:
            continue
        if action.get("write_type") == "overwrite" and len(incoming) == 1:
            prior = _overwrite(cur, space, part, key, prior)
            break
        if action.get("status") == 1:
            parent = prior.get(action.get("target_id"))
            if parent and parent["status"] == 1:
                updates[key] = {**action, "target_id": parent["parent_decision_id"]}
    part["snapshot"] = _snapshot(list(prior.values()))
    return prior


def owner_of(change: dict, changes: dict) -> str | None:
    """Only archived versions follow later swaps. An objection never does."""
    from .add_merge import StaleSnapshot

    owner = change["target_id"]
    if change["status"] == EntryStatus.ARCHIVED:
        seen = set()
        while owner in changes and changes[owner]["status"] == EntryStatus.ARCHIVED:
            if owner in seen:
                raise StaleSnapshot("dec.status circular ownership")
            seen.add(owner)
            owner = changes[owner]["target_id"]
    return owner
