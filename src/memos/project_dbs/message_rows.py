"""Whole messages from their messages rows.

A messages row is one fragment of one field of a message ([source_start, source_end) in code
points). The rows of a field cover it whole and may overlap (dialog windows), so a field is
rebuilt by taking its rows in source_start order and appending what each adds past the text
already joined. A message is the rows of one (project, conversation, message_seq): message_id
alone can repeat in a conversation, since a message delivered twice is stored twice.
"""

from __future__ import annotations

import re

from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


_CALL_PATH = re.compile(r"/tool_calls/(\d+)/function/arguments")
_ATTACHMENT_PATH = re.compile(r"/attachments/(\d+)/text")
SOURCE_PATH = re.compile(
    r"/(?:content|tool_calls/[0-9]{1,8}/function/arguments|attachments/[0-9]{1,8}/text)"
)
# Columns a whole message takes from its rows (all rows of a message share them).
MESSAGE_COLUMNS = ("project_id", "conversation_key", "message_id", "message_seq", "turn_seq",
                   "role", "agent_id", "chat_time", "accept_time", "task_id")  # fmt: skip
# Columns the rebuild reads; select them (or more) to rebuild.
ROW_COLUMNS = (*MESSAGE_COLUMNS, "chunk_seq", "tool_name", "tool_call_id", "source_path",
               "source_start", "source_end", "content", "attachment")  # fmt: skip


# The candidate cutoff and final message ordering use the same coverage scale.
MAX_MESSAGE_KEYWORDS = 8
EXTRA_KEYWORD_BONUS = 0.06
MAX_EXTRA_KEYWORDS = 3


def message_rank_terms(text: str) -> tuple[str, ...]:
    """Deduplicate the selected keywords. Keep unbounded raw fallback queries out of SQL expansion."""
    words = text.casefold().split(maxsplit=MAX_MESSAGE_KEYWORDS)
    if len(words) > MAX_MESSAGE_KEYWORDS:
        return ()
    return tuple(dict.fromkeys(words))


def join_field(rows: Iterable[Mapping[str, Any]]) -> str:
    """One field from its rows: in source_start order, each row's text past the joined end."""
    pieces: list[str] = []
    end = 0
    for row in sorted(rows, key=lambda r: (r["source_start"], r["source_end"])):
        if row["source_end"] <= end and pieces:
            continue
        pieces.append(row["content"][max(0, end - row["source_start"]) :])
        end = max(end, row["source_end"])
    return "".join(pieces)


def _attachment(value: Any) -> dict[str, Any]:
    if value is None:
        return {}
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    return {k: v for k, v in dict(value).items() if v is not None}


def rebuild_message(rows: list[Mapping[str, Any]]) -> dict[str, Any]:
    """One whole message from all of its rows: content, tool_calls (id, function name and
    arguments), tool_call_id and attachments (the JSON of each, with its text once done)."""
    first = min(rows, key=lambda row: row["chunk_seq"])
    message = {name: first.get(name) for name in MESSAGE_COLUMNS}
    fields: dict[str, list[Mapping[str, Any]]] = {}
    for row in rows:
        fields.setdefault(row["source_path"], []).append(row)
    content = fields.get("/content", [])
    message["content"] = join_field(content)
    calls = []
    attachments = []
    for path, field_rows in fields.items():
        if match := _CALL_PATH.fullmatch(path):
            head = field_rows[0]
            calls.append((int(match[1]), {
                "id": head["tool_call_id"],
                "type": "function",
                "function": {"name": head["tool_name"], "arguments": join_field(field_rows)},
            }))  # fmt: skip
        elif match := _ATTACHMENT_PATH.fullmatch(path):
            head = min(field_rows, key=lambda row: row["source_start"])
            item = _attachment(head.get("attachment"))
            if item.get("status") == "done":
                item["text"] = join_field(field_rows)
            attachments.append((int(match[1]), item))
    message["tool_calls"] = [call for _, call in sorted(calls, key=lambda p: p[0])] or None
    message["tool_call_id"] = first.get("tool_call_id") if first["role"] == "tool" else None
    message["attachments"] = [item for _, item in sorted(attachments, key=lambda p: p[0])]
    return message


def rebuild_messages(rows: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Whole messages from rows, one per (project, conversation, message_seq), in the order
    their first rows come."""
    grouped: dict[tuple, list[Mapping[str, Any]]] = {}
    for row in rows:
        key = (row["project_id"], row["conversation_key"], row["message_seq"])
        grouped.setdefault(key, []).append(row)
    return [rebuild_message(group) for group in grouped.values()]


def as_row(value: Any) -> Mapping[str, Any]:
    """A row as a mapping: a Message model, or a database row already."""
    return value.model_dump() if hasattr(value, "model_dump") else value
