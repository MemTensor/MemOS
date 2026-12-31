"""Resolve a queued Decision edit against the current lineage and the source message."""

from __future__ import annotations

from typing import Any

from memos.project_dbs import sql

from .types import time_key


def decision_time(row: dict) -> float:
    """A promoted vote or retained rule takes effect after its original proposal."""
    return time_key(row.get("effective_time") or row.get("chat_time"))


def at_or_after(operation: dict, existing: dict) -> bool:
    """Prefer source order on ties. Sequence numbers are local to a conversation."""
    ours = decision_time(operation)
    other = decision_time(existing)
    if ours != other:
        return ours > other
    conversation = operation.get("conversation_id")
    if conversation and conversation == existing.get("conversation_id"):
        a, b = operation.get("message_seq"), existing.get("message_seq")
        if type(a) is int and type(b) is int:
            return a >= b
    return True


def resolve_target(cur: Any, space: str, source: str, operation: dict) -> str:
    """Used both before entering a queue and under the final write gate."""
    return follow_target(lineage(cur, space, [source]), source, operation)


def lineage(cur: Any, space: str, sources: list[str]) -> dict:
    """Load the union of all chains once under the Space gate."""
    cur.execute(sql.DECISION_LINEAGE, (space, sources, space))
    return {row["id"]: row for row in cur.fetchall()}


def follow_target(chain: dict, source: str, operation: dict) -> str:
    seen = set()
    while source in chain and source not in seen:
        seen.add(source)
        previous = chain[source]
        if operation.get("historical_ref") and not previous.get("correction_id"):
            break
        branches = previous.get("topic_successors") or {}
        branch = next((branches[t] for t in operation.get("topic_ids", ()) if t in branches), None)
        successor = chain.get(branch or previous["successor"])
        if not successor:
            break
        if (
            not branch
            and previous["kind"] != "modify"
            and (operation.get("target_mode") == "fixed" or not at_or_after(operation, successor))
        ):
            break
        source = successor["id"]
    return source


def modify_failure(cur: Any, space: str, batch: dict, key: str, current: dict) -> dict | None:
    """Separate physical queue transfers from conflicts on the edited item itself."""
    change = batch["updates"].get(key, {})
    if change.get("write_type") != "modify":
        return None
    row = batch["rows"][key]
    sources = [
        p
        for p in row["extra"].get("supersedes", [])
        if p in batch["snapshot"] and batch["snapshot"][p][0] != 2
    ]
    operation = {
        "target_mode": change.get("target_mode", "latest"),
        "historical_ref": change.get("historical_ref", False),
        "topic_ids": change.get("target_topic_ids") or row.get("topic_ids", []),
        "chat_time": row["chat_time"],
        "conversation_id": row.get("conversation_id"),
        "message_seq": row.get("message_seq"),
    }
    for source in sources:
        expected = batch["snapshot"][source][2]
        actual = current.get(source, (None, None, None))[2]
        target = source
        if current.get(source, (None,))[0] == 1 or operation["topic_ids"]:
            chain = lineage(cur, space, [source])
            target = follow_target(chain, source, operation)
            if target != source and chain[source].get("topic_successors"):
                actual = chain[target]["version"]
        if (
            expected == actual
            and target == source
            and "decision:" + target not in batch.get("busy_entries", ())
        ):
            continue
        failure = {
            **operation,
            "write_type": "modify",
            "entry_type": "decision",
            "entry_ids": [key],
            "draft_ids": [row["draft_id"]],
            "reason": "version_conflict",
            "roots": [target],
            "source_id": source,
            "expected_version": expected,
            "actual_version": actual,
        }
        if expected == actual:
            failure["deferred"] = True
        if len(sources) == 1 and not batch.get("retained") and not row["extra"].get("scope_from"):
            failure["decision_edit"] = {
                "key": key,
                "source": target,
                "action": change,
                "before": batch.get("basis", {}).get(source),
                "after": row["content"],
                "draft": row["extra"].get("draft_content", row["content"]),
            }
        return failure
    return None


def historical_edits(batch: dict, prior: list[dict], incoming: list[str]) -> dict:
    """Run only after checking version, item queue and the message-time target."""
    archived = {r["id"]: r for r in prior if r["status"] == 1 and r["parent_decision_id"]}
    targets = {}
    for key in incoming:
        action = batch["updates"].get(key, {})
        if action.get("write_type") != "modify" and not (
            action.get("write_type") == "overwrite" and action.get("target_mode") == "fixed"
        ):
            continue
        sources = batch["rows"][key]["extra"].get("supersedes", ())
        if len(sources) == 1 and sources[0] in archived:
            targets[key] = archived[sources[0]]
    return targets


def advance_history(
    cur: Any, space: str, source: str, target: str, version: int, kind: str
) -> None:
    from .add_merge import StaleSnapshot
    from .add_store import json_value

    metadata = {"successor_kind": kind, "successor_id": target}
    if kind == "modify":
        metadata.update(correction_id=target, item_version=version + 1)
    cur.execute(
        sql.ADVANCE_DECISION_HISTORY,
        (json_value(metadata), space, source),
    )
    if cur.rowcount != 1:
        raise StaleSnapshot("dec.status historical revision lost its predecessor")
