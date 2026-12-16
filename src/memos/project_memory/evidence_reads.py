"""Read original messages through the messages rows of the Episodes that grant them.

Every read here is scoped by the Episodes' message ranges (GRANTS): a row is visible when its
message_seq lies in the range of an Episode of a space the caller may read. A message is
rebuilt from its rows (`memos.project_dbs.message_rows`), so a field is read whole and paged by
code points even when it was stored as several rows.

`message_id` alone can repeat in a conversation (a message delivered twice is stored twice); a
read takes the occurrence inside the Episode range being read, otherwise the latest message_seq.
"""

import re

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.message_rows import join_field, rebuild_messages
from memos.project_memory.add_evidence import source_ref, text_at


def installed(cur: Any) -> bool:
    """The rows layout (messages.chunk_kind) plus the Episodes that grant reads."""
    cur.execute(sql.EVIDENCE_INSTALLED)
    return cur.fetchone() is not None


PATH = re.compile(r"/(?:content|tool_calls/[0-9]{1,8}/function/arguments)", re.ASCII)


def read_message(
    cur, params: dict, conversation: str, message_id: str, path: str, start: int, limit: int
) -> dict | None:
    if not PATH.fullmatch(path):
        return None
    cur.execute(
        sql.READ_MESSAGE_FIELD,
        {**params, "conversation": conversation, "message_id": message_id, "path": path},
    )
    rows = list(cur)
    if not rows:
        return None
    text = join_field([row for row in rows if row["message_seq"] == rows[0]["message_seq"]])
    if start > len(text):
        return None
    end = min(start + limit, len(text))
    return {
        "conversation_key": conversation,
        "source_ref": source_ref(message_id, path, start, end),
        "content": text[start:end],
        "next_start": end if end < len(text) else None,
    }


def _turn_starts(cur: Any, messages: list[dict]) -> dict[tuple[str, int], str]:
    """The message that opened each turn of the matched messages (the old turn_id)."""
    turns = {(message["conversation_key"], message["turn_seq"]) for message in messages}
    if not turns:
        return {}
    cur.execute(
        sql.TURN_STARTS,
        {
            "projects": sorted({message["project_id"] for message in messages}),
            "conversations": sorted({key[0] for key in turns}),
            "turns": sorted({key[1] for key in turns}),
        },
    )
    rows = cur.fetchall()
    found = (
        {(row["conversation_key"], row["turn_seq"]): row["message_id"] for row in rows}
        if rows and isinstance(rows[0], dict)
        else {(row[0], row[1]): row[2] for row in rows}
    )
    return {key: found.get(key) for key in turns if found.get(key)}


def grep_messages(
    cur: Any,
    params: dict,
    *,
    pattern: str,
    role: str | None,
    tool_name: str | None,
    ignore_case: bool,
    conversation: str | None,
    after: tuple | None,
    limit: int,
) -> dict:
    # Match a literal per message (any row), then scan each field whole, so a match crossing
    # two rows is found as well. POSIX literal mode also does not depend on the tokenizer.
    cur.execute(
        sql.GREP_MESSAGES,
        {
            **params,
            "conversation": conversation,
            "role": role,
            "tool": tool_name,
            "after_conversation": after[0] if after else None,
            "after_seq": after[1] if after else None,
            "regex": ("(?iq)" if ignore_case else "(?q)") + pattern,
        },
    )
    messages = rebuild_messages(cur.fetchall())
    starts = _turn_starts(cur, messages)
    literal = re.compile(re.escape(pattern), re.IGNORECASE if ignore_case else 0)
    matches = []
    cursor = None
    for row in messages:
        fields = [
            "/content",
            *(f"/tool_calls/{i}/function/arguments" for i, _ in enumerate(row["tool_calls"] or [])),
        ]
        for path in sorted(fields):
            text = text_at(row, path) or ""
            for found in literal.finditer(text):
                start, end = found.start(), found.end()
                position = (row["conversation_key"], row["message_seq"], path, start)
                if after is not None and position <= after:
                    continue
                if len(matches) == limit:
                    return {"matches": matches, "next_cursor": cursor}
                matches.append(
                    {
                        "conversation_key": row["conversation_key"],
                        "turn_id": starts.get((row["conversation_key"], row["turn_seq"])),
                        "source_ref": source_ref(row["message_id"], path, start, end),
                        "content": text[max(0, start - 80) : end + 80],
                    }
                )
                cursor = position
    return {"matches": matches, "next_cursor": None}
