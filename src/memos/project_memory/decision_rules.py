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
    from .add_merge import StaleSnapshot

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
    resolving = set(action.get("resolved_parents", ()))
    if head == key and action.get("close_objections"):
        # Only the cited version can be settled. A shared rule narrowed to
        # some Topics needs a new judgment if it became disputed meanwhile.
        for vote in family.values():
            parent = vote["parent_decision_id"]
            if vote["status"] != EntryStatus.CONFLICT or parent not in previous:
                continue
            topics = set(family[parent]["topic_ids"])
            chosen = set(action.get("target_topic_ids") or row["topic_ids"])
            if topics & chosen and topics - chosen:
                raise StaleSnapshot("dec.status disputed scope changed during judgment")
            resolving.add(parent)
    if resolving and (head != key or not resolving.issubset(roots & family.keys())):
        raise StaleSnapshot("dec.status disputed parent changed during judgment")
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
            if r["parent_decision_id"] in resolving:
                if not at_or_after(row, r):
                    raise StaleSnapshot("dec.status newer objection during judgment")
                updates[r["id"]] = {"status": 1, "target_id": key, "reason": action["reason"]}
            elif judged.get("status") == 1 and judged.get("target_id") == key:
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


def _splice(family: dict, root: str, key: str, source: dict | None) -> None:
    """Maintain both directions of the immediate edge, without moving physical owners."""
    from .add_merge import StaleSnapshot

    def insert_before(node: str, predecessor: str | None) -> None:
        edges = family[node]["edges"]
        if predecessor in edges:
            edges[edges.index(predecessor)] = key
        else:
            edges.append(key)
        if source:
            # advance_history already moved the cited row forward and retained
            # the old successor on the amendment. Repair only the reverse link.
            return
        kind = "overwrite"
        if predecessor:
            kind = family[predecessor]["successor_kind"] or kind
            family[key]["edges"].append(predecessor)
            family[predecessor]["delta"].update(successor_id=key, successor_kind="overwrite")
        family[key]["delta"].update(successor_id=node, successor_kind=kind)

    if source:
        # A fixed correction belongs to the named item even if a newer rule
        # became active in the meantime. The date cannot pick a different item.
        successor = source.get("successor_id") or root
        if successor not in family or source["id"] not in family:
            raise StaleSnapshot("dec.status cited decision no longer belongs to parent")
        insert_before(successor, source["id"])
        return
    # A late overwrite has no fixed anchor. Compare source order on timestamp
    # ties, but never infer succession between separate branches of a merge.
    node = root
    seen = set()
    while node not in seen:
        seen.add(node)
        children = [k for k in family[node]["edges"] if k in family and k != key]
        if len(children) != 1:
            insert_before(node, None)
            return
        (child,) = children
        if at_or_after(family[key], family[child]):
            insert_before(node, child)
            return
        node = child
    raise StaleSnapshot("dec.status circular predecessor path")


def link_history(cur: Any, space: str, pending: dict, changes: dict, history: dict) -> None:
    """Patch only the edges adjoining a historical correction or a late overwrite."""
    from .add_merge import StaleSnapshot
    from .add_store import json_value

    additions = {}
    for key in pending:
        change = changes[key]
        if key in history:
            root = history[key]["parent_decision_id"]
        elif change["status"] == EntryStatus.ARCHIVED and change["target_id"] not in pending:
            root = change["target_id"]
        else:
            continue
        additions.setdefault(root, []).append(key)
    if not additions:
        return
    cur.execute(sql.DECISION_LINEAGES, (space, list(additions), list(additions)))
    families = {}
    for row in cur.fetchall():
        root = row["parent_decision_id"] or row["id"]
        families.setdefault(root, {})[row["id"]] = {
            **row,
            "edges": list(row["predecessors"] or []),
            "delta": {},
        }
    for root, keys in additions.items():
        family = families.get(root, {})
        if root not in family or not set(keys).issubset(family):
            raise StaleSnapshot("dec.status historical version no longer belongs to parent")
        for key in keys:
            _splice(family, root, key, history.get(key))
        for key, row in family.items():
            if row["edges"] != (row["predecessors"] or []):
                row["delta"]["supersedes"] = row["edges"]
            if row["delta"]:
                cur.execute(sql.SET_DECISION_LINKS, (json_value(row["delta"]), space, key))
