"""Independent input copies for Decision and Timeline, before any window is sized."""

from __future__ import annotations

from itertools import groupby

from .common import _EXPERIENCE_NOTE, _ROLE_AGENT, _ROLE_MEMBER, _attachment_inputs, _turn_order


def reading_turns(messages: list[dict]) -> list[list[dict]]:
    """Group before filtering so a missing tool row cannot move a turn boundary."""
    turns = []
    for _, group in groupby(messages, key=lambda m: m.get("turn_id") or m["message_id"]):
        source = list(group)
        rows = []
        for msg in source:
            role = msg["role"]
            content = msg.get("content") or ""
            if role in _ROLE_AGENT:
                content = _EXPERIENCE_NOTE.sub("", content)
            elif role not in _ROLE_MEMBER:
                continue
            attached = _attachment_inputs(msg)
            if not content.strip() and not attached:
                continue
            row = {"id": str(msg["message_id"]), "role": role, "content": content}
            if attached:
                row["attachments"] = attached
            if msg.get("role_name"):
                row["speaker"] = msg["role_name"]
            rows.append(row)
        if rows:
            turns.append((_turn_order(source[0]), rows))
    turns.sort(key=lambda pair: pair[0])
    return [rows for _, rows in turns]
