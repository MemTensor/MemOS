"""Resolve a queued Decision edit against the current lineage and the source message."""

from __future__ import annotations

from typing import Any

from .types import time_key


def at_or_after(operation: dict, existing: dict) -> bool:
    """Prefer source order on ties. Sequence numbers are local to a conversation."""
    ours = time_key(operation.get("chat_time"))
    other = time_key(existing.get("chat_time"))
    if ours != other:
        return ours > other
    conversation = operation.get("conversation_id")
    if conversation and conversation == existing.get("conversation_id"):
        a, b = operation.get("message_seq"), existing.get("message_seq")
        if type(a) is int and type(b) is int:
            return a >= b
    return True


# The physical parent is flattened for retrieval. Retain each immediate replacement
# separately so an earlier edit can stop at B when A, B and C now point to D.
# Only a modification continues the same logical Decision for a fixed reference.
_CHAIN = """WITH RECURSIVE lineage AS (
    SELECT id,status,chat_time,parent_decision_id,extra FROM project_entries
    WHERE space_id=%s AND entry_type='decision' AND id=ANY(%s)
    UNION
    SELECT e.id,e.status,e.chat_time,e.parent_decision_id,e.extra FROM lineage l
    JOIN project_entries e ON (
        (l.status=1 AND e.id=COALESCE(l.extra->>'successor_id', l.parent_decision_id))
        OR e.id IN (SELECT value FROM jsonb_each_text(l.extra->'topic_successors')))
    WHERE e.space_id=%s AND e.entry_type='decision'
)
SELECT id, chat_time, extra->'message_seq' AS message_seq,
    extra->>'conversation_id' AS conversation_id,
    COALESCE(extra->>'successor_id',parent_decision_id) AS successor,
    extra->'topic_successors' AS topic_successors,
    COALESCE((extra->>'item_version')::bigint,1) AS version,
    extra->>'successor_kind' AS kind FROM lineage"""


def resolve_target(cur: Any, space: str, source: str, operation: dict) -> str:
    """Used both before entering a queue and under the final write gate."""
    return follow_target(lineage(cur, space, [source]), source, operation)


def lineage(cur: Any, space: str, sources: list[str]) -> dict:
    """Load the union of all chains once under the Space gate."""
    cur.execute(_CHAIN, (space, sources, space))
    return {row["id"]: row for row in cur.fetchall()}


def follow_target(chain: dict, source: str, operation: dict) -> str:
    seen = set()
    while source in chain and source not in seen:
        seen.add(source)
        previous = chain[source]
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
        if batch["updates"].get(key, {}).get("write_type") != "modify":
            continue
        sources = batch["rows"][key]["extra"].get("supersedes", ())
        if len(sources) == 1 and sources[0] in archived:
            targets[key] = archived[sources[0]]
    return targets


def advance_history(cur: Any, space: str, source: str, target: str, version: int) -> None:
    from .add_merge import StaleSnapshot
    from .add_store import json_value

    metadata = {"successor_kind": "modify", "successor_id": target, "item_version": version + 1}
    cur.execute(
        """UPDATE project_entries SET extra=extra || %s::jsonb,version=version+1,
        update_time=clock_timestamp() WHERE space_id=%s AND id=%s
        AND entry_type='decision' AND status=1""",
        (json_value(metadata), space, source),
    )
    if cur.rowcount != 1:
        raise StaleSnapshot("dec.status historical revision lost its predecessor")
