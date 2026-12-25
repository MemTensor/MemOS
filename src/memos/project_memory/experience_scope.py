"""Fork a shared card only when the change has a narrower scope than its owner."""

from __future__ import annotations

import json

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.postgres_writer import stable_entry_id

from .experience_action import MODIFICATIONS
from .judge import ModelError


def select_scope(reply: dict, available: list[str], assigned: list[str]) -> list[str]:
    """A direct overlap is the conservative default for pre-scope model responses."""
    if reply["action"] not in MODIFICATIONS:
        return []
    default = set(assigned).intersection(available)
    scope = reply.get("topic_ids")
    if scope is not None and (
        not isinstance(scope, list)
        or not scope
        or any(not isinstance(t, str) or t not in available for t in scope)
        or (default and not default.issuperset(scope))
    ):
        raise ModelError("experience topic_ids must stay within the applicable candidate topics")
    selected = set(scope or default)
    if selected and selected < set(available):
        return sorted(selected)
    return []


def prepare_splits(
    actions: dict, updates: dict, rows: dict, owners: dict, snapshots: dict, positions: dict
) -> None:
    """Later drafts in the same S4 task see only their branch, even before the SQL commit."""
    for source, edit in actions.items():
        scope = edit.get("split_topics")
        if not scope:
            continue
        row = rows[source]
        remaining = [t for t in row["topic_ids"] if t not in scope]
        if not remaining:
            continue
        destination = stable_entry_id("experience", "split:" + json.dumps([source, scope]))
        branch = updates.pop(source)
        branch.update(id=destination, topic_ids=scope, split_from=source)
        branch.pop("row_version", None)
        branch["revision_id"] = destination + "@" + branch["revision_id"].rsplit("@", 1)[-1]
        updates[destination] = branch
        edit["destination_id"] = destination
        owners[destination] = scope[0]
        row["topic_ids"] = remaining
        if owners[source] not in remaining and remaining[0] in snapshots:
            owners[source] = remaining[0]
            if source in positions:
                positions[source] = next(
                    i
                    for i, r in enumerate(snapshots[remaining[0]]["experiences"])
                    if r["id"] == source
                )


def retry_candidates(draft: dict) -> list[str]:
    """A preceding writer may already have materialized a requested branch."""
    keys = draft["retry_entry_ids"]
    actions = draft.get("experience_actions", {})
    branches = [dest for k in keys if (dest := actions.get(k, {}).get("destination_id"))]
    return list(dict.fromkeys([*keys, *branches]))


def resolve_retries(draft: dict, rows: dict) -> dict:
    """Keep the logical operation while restricting a queued edit to its original Topics."""
    actions = dict(draft.get("experience_actions", {}))
    if not actions:
        return draft
    keys = []
    required = set(draft.get("required_entry_ids", ()))
    for source in draft["retry_entry_ids"]:
        edit = actions.get(source, {})
        destination = edit.get("destination_id")
        scope = set(edit.get("split_topics") or ())
        if not destination and not scope:
            keys.append(source)
            continue
        branch = rows.get(destination, {})
        if scope and branch.get("split_from") == source and scope.issubset(branch["topic_ids"]):
            updated = {**actions.pop(source), "target_id": destination}
            updated.pop("destination_id")
            if scope == set(branch["topic_ids"]):
                updated.pop("split_topics")
            actions[destination] = updated
            keys.append(destination)
            required.discard(source)
            required.add(destination)
        elif not branch and scope and scope.issubset(rows.get(source, {}).get("topic_ids", ())):
            # No split yet. This operation can still create its proposed branch.
            keys.append(source)
        else:
            # A missing branch must never turn an amendment into a new card or
            # let the model rewrite the sibling left on the old ID.
            required.add(source)
    return {
        **draft,
        "retry_entry_ids": keys,
        "required_entry_ids": sorted(required),
        "experience_actions": actions,
    }


def source_ids(changes: dict) -> set[str]:
    return {
        edit["target_id"]
        for item in changes.get("draft_entries", {}).values()
        for edit in item.get("experience_actions", {}).values()
        if edit.get("destination_id")
    }


def follow_existing(item: dict, edit: dict, destination: str) -> None:
    """The queued operation keeps its identity while its lock and receipt follow the new row."""
    previous = edit["target_id"]
    item["entries"] = [destination if key == previous else key for key in item["entries"]]
    item["modifications"][destination] = item["modifications"].pop(previous)
    edit["target_id"] = destination
    edit.pop("split_topics", None)
    edit.pop("destination_id", None)


def detach(cur: Any, current: dict, entry: Any, destination: str, scope: list[str]) -> None:
    """Unlink the old copy only after the child has passed its own version check."""
    others = [tid for tid in current["topic_ids"] if tid not in scope]
    if not others:
        return
    cur.execute(
        sql.DETACH_EXPERIENCE_BRANCH,
        (others, current["id"], current["space_id"]),
    )
    entry.extra = entry.extra.model_copy(
        update={
            "split_from": current["id"],
            "revision_id": destination + "@" + entry.extra.revision_id.rsplit("@", 1)[-1],
        }
    )
    entry.id = destination
    entry.version = 1
    entry.topic_ids = scope
    current["topic_ids"] = others
    current["version"] += 1
