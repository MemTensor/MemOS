"""Turns: one question-and-answer skeleton per round of a conversation, for retrieval.

A Turn runs from a member message to the message before the next member message (`system`
messages are left out). Its skeleton is the member words, the last Agent reply and the names
of the tools used, which fits one vector. A member message of at most SHORT_TURN_CHARS
characters ("ok", "继续") carries its meaning in the round before, so it joins that Turn
instead of opening one.

Acceptance stays model-free: it rewrites the conversation's last Turn and adds new ones in the
same transaction, and a rewritten skeleton loses its vector. The vector is filled by the Add
worker when an Episode over those messages is extracted (embed_turns); a failure leaves it
empty for the next Episode.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.log import get_logger

from .add_index import _vectors


if TYPE_CHECKING:
    from collections.abc import Callable

    from .add_store import PostgresAddStore


logger = get_logger(__name__)

SHORT_TURN_CHARS = 4
# Text sent to the embedder; the stored skeleton stays whole.
EMBED_CHARS = 6000


def _short(message: dict[str, Any]) -> bool:
    return len((message.get("content") or "").strip()) <= SHORT_TURN_CHARS


def group_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Messages in message_seq order grouped into Turns; non-user messages before the first
    member message form a Turn of their own."""
    turns: list[list[dict[str, Any]]] = []
    for message in messages:
        if message["role"] == "system":
            continue
        if not turns or (message["role"] == "user" and not _short(message)):
            turns.append([])
        turns[-1].append(message)
    return turns


def turn_skeleton(messages: list[dict[str, Any]]) -> str:
    """Member words, the last Agent reply and the tools used, one line each when present."""
    member = "\n".join(
        m["content"].strip() for m in messages if m["role"] == "user" and m.get("content")
    )
    reply = next(
        (
            m["content"].strip()
            for m in reversed(messages)
            if m["role"] == "assistant" and (m.get("content") or "").strip()
        ),
        "",
    )
    tools = dict.fromkeys(
        call["function"]["name"]
        for m in messages
        for call in m.get("tool_calls") or []
        if isinstance(call, dict)
        and isinstance(call.get("function"), dict)
        and call["function"].get("name")
    )
    lines = []
    if member:
        lines.append(f"成员：{member}")
    if reply:
        lines.append(f"Agent：{reply}")
    if tools:
        lines.append(f"工具：{'、'.join(tools)}")
    return "\n".join(lines)


def sync_turns(cursor: Any, project_id: str, conversation_key: str, first_new_seq: int) -> None:
    """Rebuild the conversation's Turns from its last stored Turn on, after the messages from
    `first_new_seq` on were inserted. Messages only ever append to a conversation, so no earlier
    Turn can change."""
    start = first_new_seq
    cursor.execute(
        """SELECT m.message_seq FROM turns t
           JOIN messages m ON m.project_id = t.project_id
                          AND m.conversation_key = t.conversation_key
                          AND m.message_id = t.turn_id
           WHERE t.project_id = %s AND t.conversation_key = %s
             AND t.message_ids @> ARRAY[(
                 SELECT message_id FROM messages
                 WHERE project_id = %s AND conversation_key = %s
                   AND message_seq < %s AND role <> 'system'
                 ORDER BY message_seq DESC LIMIT 1)]::text[]""",
        (project_id, conversation_key, project_id, conversation_key, first_new_seq),
    )
    row = cursor.fetchone()
    if row is not None:
        start = row["message_seq"]
    cursor.execute(
        """SELECT message_id, role, content, tool_calls FROM messages
           WHERE project_id = %s AND conversation_key = %s AND message_seq >= %s
           ORDER BY message_seq""",
        (project_id, conversation_key, start),
    )
    for turn in group_turns(cursor.fetchall()):
        cursor.execute(
            """INSERT INTO turns (project_id, conversation_key, turn_id, message_ids, content)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (project_id, conversation_key, turn_id) DO UPDATE
               SET message_ids = EXCLUDED.message_ids, content = EXCLUDED.content,
                   embedding = CASE WHEN turns.content = EXCLUDED.content
                                    THEN turns.embedding END""",
            (
                project_id,
                conversation_key,
                turn[0]["message_id"],
                [m["message_id"] for m in turn],
                turn_skeleton(turn),
            ),
        )


def backfill_turns(cursor: Any) -> int:
    """Build Turns for conversations stored before the turns table existed; returns how many
    conversations were filled."""
    cursor.execute(
        """SELECT DISTINCT m.project_id, m.conversation_key FROM messages m
           WHERE NOT EXISTS (SELECT 1 FROM turns t WHERE t.project_id = m.project_id
                                                    AND t.conversation_key = m.conversation_key)"""
    )
    conversations = cursor.fetchall()
    for row in conversations:
        sync_turns(cursor, row["project_id"], row["conversation_key"], 1)
    return len(conversations)


def embed_turns(
    store: PostgresAddStore,
    embedder: Callable[[list[str]], list[list[float]]] | None,
    project_id: str,
    conversation_key: str,
    message_ids: list[str],
) -> int:
    """Fill the vectors of the Turns over these messages that have none; a skeleton rewritten
    in the meantime keeps its empty vector. Returns how many were filled."""
    if embedder is None or not message_ids:
        return 0
    with store.transaction() as cursor:
        cursor.execute(
            """SELECT turn_id, content FROM turns
               WHERE project_id = %s AND conversation_key = %s
                 AND message_ids && %s::text[] AND embedding IS NULL AND content <> ''
               ORDER BY turn_id""",
            (project_id, conversation_key, message_ids),
        )
        pending = cursor.fetchall()
    if not pending:
        return 0
    try:
        vectors = _vectors(embedder, [row["content"][:EMBED_CHARS] for row in pending], store.dim)
    except Exception as exc:
        logger.warning("Project memory Turn embedding unavailable (%s)", type(exc).__name__)
        return 0
    filled = 0
    with store.transaction() as cursor:
        for row, vector in zip(pending, vectors, strict=True):
            cursor.execute(
                """UPDATE turns SET embedding = %s::vector
                   WHERE project_id = %s AND conversation_key = %s AND turn_id = %s
                     AND content = %s AND embedding IS NULL""",
                (vector, project_id, conversation_key, row["turn_id"], row["content"]),
            )
            filled += cursor.rowcount
    return filled
