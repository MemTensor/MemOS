"""Turns: one question-and-answer skeleton per Add request, for retrieval.

One Add request is one Turn: the conversation's non-system messages that request accepted
first (`messages.task_id`), in message_seq order. Its skeleton is the member words, the last
Agent reply and the names of the tools used, which fits one vector. S1 (SegmentStep) writes the
Turns of an Episode and their vectors; acceptance writes none.
"""

from __future__ import annotations

from typing import Any


# Text sent to the embedder; the stored skeleton stays whole.
EMBED_CHARS = 6000


def request_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Non-system messages in message_seq order, grouped by the request that sent them."""
    turns: list[list[dict[str, Any]]] = []
    for message in messages:
        if message["role"] == "system":
            continue
        if not turns or turns[-1][-1]["task_id"] != message["task_id"]:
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
