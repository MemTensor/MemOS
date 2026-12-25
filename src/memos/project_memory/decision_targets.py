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
    WHERE space_id=%s AND entry_type='decision' AND id=%s
    UNION
    SELECT e.id,e.status,e.chat_time,e.parent_decision_id,e.extra FROM lineage l
    JOIN project_entries e ON e.id=COALESCE(l.extra->>'successor_id', l.parent_decision_id)
    WHERE e.space_id=%s AND e.entry_type='decision' AND l.status=1
)
SELECT id, chat_time, extra->'message_seq' AS message_seq,
    extra->>'conversation_id' AS conversation_id,
    COALESCE(extra->>'successor_id',parent_decision_id) AS successor,
    extra->>'successor_kind' AS kind FROM lineage"""


def resolve_target(cur: Any, space: str, source: str, operation: dict) -> str:
    """Used both before entering a queue and under the final write gate."""
    cur.execute(_CHAIN, (space, source, space))
    chain = {row["id"]: row for row in cur.fetchall()}
    while source in chain:
        previous = chain.pop(source)
        successor = chain.get(previous["successor"])
        if not successor:
            break
        if previous["kind"] != "modify" and (
            operation.get("target_mode") == "fixed" or not at_or_after(operation, successor)
        ):
            break
        source = successor["id"]
    return source
