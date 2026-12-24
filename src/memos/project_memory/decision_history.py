"""Version edges are independent of physical ownership and message sources."""

from __future__ import annotations

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import EntryStatus

from .add_store import json_value
from .judge import ModelError
from .types import time_key


INSTRUCTIONS = """
An active parent may contain historical_versions. These are superseded, never
current. For a correction ONLY to a historical version, return one NEW action
{"id":"d1","action":"historical","target_id":"d0.h1","reason":"corrects an earlier version only"}.
For an objection ONLY to a historical version use conflict with that version's ID.
These are exceptions to the active target rule. In selection, match the owning
active ID (update or conflict), NEVER its .h ID. Do not change the active parent.
Example: correct the original 30s to 35s, keeping today's 60s -> historical.
If the text mentions a past value but changes today's 60s to 75s, replace the
ACTIVE 60s rule normally. Do not use historical or create a second active rule.
If the intended historical version is missing or ambiguous, reject this draft.
"""


def versions(cur: Any, space: str, roots: list[str]) -> dict[str, list[dict]]:
    if not roots:
        return {}
    cur.execute(sql.DECISION_VERSIONS, (space, roots))
    history = {}
    for version in cur.fetchall():
        parent = version.pop("parent_decision_id")
        version["chat_time"] = str(version["chat_time"])
        history.setdefault(parent, []).append(dict(version))
    return history


def amendment(item: dict, known: dict, pending: set, pairs: set | None) -> dict:
    """Only server-issued version labels on an eligible parent can be referenced."""
    key, target = item["id"], item.get("target_id")
    if key in pending:
        for root, row in known.items():
            if pairs is not None and frozenset((key, root)) not in pairs:
                continue
            for version in row.get("historical_versions", []):
                if version["id"] == target:
                    if time_key(known[key]["chat_time"]) < time_key(version["chat_time"]):
                        raise ModelError("dec.status historical target is newer than amendment")
                    return {
                        "status": EntryStatus.CONFLICT
                        if item["action"] == "conflict"
                        else EntryStatus.ARCHIVED,
                        "reason": item["reason"],
                        "target_id": root,
                        "historical_target": target,
                    }
    raise ModelError("dec.status use an available historical version of a selected parent")


def _splice(family: dict, root: str, key: str, anchor: str | None) -> None:
    """Insert below the live head. Do not reorder unrelated predecessor branches."""
    from .add_merge import StaleSnapshot

    # Walk the specific branch containing the corrected version, if specified.
    path = {}
    if anchor:
        parent = {child: k for k, r in family.items() for child in r["edges"]}
        node = anchor
        while node != root:
            if parent.get(node) in path or node not in parent:
                # Older writers stored only the flat family membership. Link
                # the detached version without dropping any existing edges.
                if node not in parent and node in family:
                    family[root]["edges"].append(node)
                    path[root] = node
                    break
                raise StaleSnapshot("dec.status version path changed")
            path[parent[node]] = node
            node = parent[node]
    node = root
    seen = set()
    while node not in seen:
        seen.add(node)
        edges = family[node]["edges"]
        children = [k for k in edges if k in family and k != key]
        if len(children) > 1 and not path:
            # Independent rules retired together have no common predecessor.
            # Do not turn one of them into the other's successor.
            edges.append(key)
            return
        child = path.get(node) or next(iter(children), None)
        if not child:
            edges.append(key)
            return
        if child == anchor or family[key]["chat_time"] >= family[child]["chat_time"]:
            edges[edges.index(child)] = key
            family[key]["edges"].append(child)
            return
        node = child
    raise StaleSnapshot("dec.status circular predecessor path")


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


def link_history(cur: Any, space: str, pending: dict, changes: dict) -> set[str]:
    """Recheck ancestry under the Space gate and write only the changed edges."""
    from .add_merge import StaleSnapshot

    additions = {}
    for key, row in pending.items():
        change = changes[key]
        target = row["extra"].get("historical_target")
        if target or (
            change["status"] == EntryStatus.ARCHIVED and change["target_id"] not in pending
        ):
            root = change["target_id"]
            if changes.get(root, {}).get("status") == EntryStatus.ARCHIVED:
                # This amendment precedes another window's change of owner.
                root = owner_of(changes[root], changes)
            additions.setdefault(root, []).append(key)
    if not additions:
        return set()
    cur.execute(sql.DECISION_LINEAGES, (space, list(additions), list(additions)))
    families = {}
    for r in cur.fetchall():
        root = r["parent_decision_id"] or r["id"]
        families.setdefault(root, {})[r["id"]] = {**r, "edges": list(r["predecessors"] or [])}
    for root, keys in additions.items():
        family = families.get(root, {})
        for key in sorted(keys, key=lambda k: (time_key(pending[k]["chat_time"]), k)):
            target = pending[key]["extra"].get("historical_target")
            if root not in family or (
                target and (target not in family or target == root or target in pending)
            ):
                raise StaleSnapshot("dec.status historical version no longer belongs to parent")
            if changes[key]["status"] == EntryStatus.ARCHIVED:
                _splice(family, root, key, target)
        for key, r in family.items():
            if r["edges"] != (r["predecessors"] or []):
                cur.execute(sql.SET_DECISION_PREDECESSORS, (json_value(r["edges"]), space, key))
    return set(additions)
