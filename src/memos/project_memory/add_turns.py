"""Turns: the messages rows of one turn and the skeleton its vector is made from.

A turn is every message of one conversation with the same `messages.turn_seq`: a user message
opens it and tool exchanges can continue it across Add requests until the final assistant
answer, a new user message or a minute of inactivity. The vector is written to `turn_embedding` on
all of its rows, and `episodes.content` keeps the full skeleton per turn for S1's continuation
judgment.

The skeleton (`turn_skeleton`) calls no model: the member's words, one line per tool call (its
name, the start of its arguments and both ends of its result) and the Agent's replies. The text
sent to the embedder is its first `EMBED_CHARS` characters (`turn_embed_text`);
`PROJECT_MEMORY_TURN_EMBED_MODE` selects between this skeleton and a model-written summary
(`summary` is not implemented yet and falls back to the skeleton with a warning).
"""

from __future__ import annotations

import logging
import os

from typing import Any


logger = logging.getLogger(__name__)

# Text sent to the embedder; episodes.content keeps the whole skeleton.
EMBED_CHARS = 6000
_CLIP = 80  # characters of a call's arguments or of either end of its result
_END = 40


def group_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """The messages of one conversation grouped by turn_seq, in message_seq order."""
    turns: list[list[dict[str, Any]]] = []
    current: int | None = None
    for message in messages:
        if message["turn_seq"] != current:
            turns.append([])
            current = message["turn_seq"]
        turns[-1].append(message)
    return turns


def _flat(text: Any) -> str:
    return " ".join(str(text or "").split())


def _clip(text: str, limit: int = _CLIP) -> str:
    return text if len(text) <= limit else text[:limit].rstrip() + "…"


def _ends(text: str) -> str:
    """Both ends of a tool result: its first and last `_END` characters."""
    text = _flat(text)
    if len(text) <= 2 * _END:
        return text
    return f"{text[:_END].rstrip()}…{text[-_END:].lstrip()}"


def _tool_lines(messages: list[dict[str, Any]]) -> list[str]:
    """One line per tool call; consecutive calls of the same tool become `name×N`, keeping the
    first call's arguments and the last call's result."""
    results = {
        message.get("tool_call_id"): message.get("content")
        for message in messages
        if message["role"] == "tool" and message.get("tool_call_id")
    }
    calls: list[dict[str, Any]] = []
    for message in messages:
        for call in message.get("tool_calls") or []:
            function = call.get("function") if isinstance(call, dict) else None
            name = function.get("name") if isinstance(function, dict) else None
            if not name:
                continue
            args = _clip(_flat(function.get("arguments")))
            result = _ends(results.get(call.get("id")) or "")
            if calls and calls[-1]["name"] == name:
                calls[-1]["count"] += 1
                calls[-1]["result"] = result or calls[-1]["result"]
            else:
                calls.append({"name": name, "args": args, "result": result, "count": 1})
    lines = []
    for call in calls:
        head = call["name"] + (f"×{call['count']}" if call["count"] > 1 else "")
        line = f"{head}({call['args']})" if call["args"] else head
        if call["result"]:
            line += f" → {call['result']}"
        lines.append(line)
    return lines


def turn_skeleton(messages: list[dict[str, Any]], *, for_prompt: bool = False) -> str:
    """The member's words, the tool calls and the Agent's replies, each section when present."""
    member = "\n".join(
        message["content"].strip()
        for message in messages
        if message["role"] == "user" and (message.get("content") or "").strip()
    )
    agent = "\n".join(
        message["content"].strip()
        for message in messages
        if message["role"] == "assistant" and (message.get("content") or "").strip()
    )
    tools = _tool_lines(messages)
    # Only localize the generated labels. Keep stored skeletons and source text intact.
    member_label, tool_label, agent_label = (
        ("Member: ", "Tools: ", "Agent: ") if for_prompt else ("成员：", "工具：", "Agent：")
    )
    sections = []
    if member:
        sections.append(member_label + member)
    if tools:
        sections.append(tool_label + "\n".join(tools))
    if agent:
        sections.append(agent_label + agent)
    return "\n".join(sections)


def episode_content(turns: list[list[dict[str, Any]]]) -> str:
    """The Episode's full skeleton: every Turn's `[turn N]` and its unclipped skeleton."""
    return "\n".join(
        f"[turn {turn[0]['turn_seq']}]\n{turn_skeleton(turn)}" for turn in turns if turn
    )


def last_turn_skeleton(content: str | None, messages: list[dict[str, Any]]) -> str:
    """The last Turn of an Episode: its `[turn N]` block from `content`, else the skeleton."""
    text = (content or "").strip()
    if text:
        marker = text.rfind("[turn ")
        if marker >= 0:
            line_end = text.find("\n", marker)
            return text[line_end + 1 :].strip() if line_end >= 0 else text[marker:]
        return text
    turns = group_turns(messages)[-1:]
    return turn_skeleton(turns[0]) if turns else ""


def embed_mode(value: str | None = None) -> str:
    """`skeleton` (default) or `summary`; anything else is a configuration error."""
    mode = (value if value is not None else os.getenv("PROJECT_MEMORY_TURN_EMBED_MODE", "")).strip()
    mode = mode or "skeleton"
    if mode not in ("skeleton", "summary"):
        raise ValueError("PROJECT_MEMORY_TURN_EMBED_MODE must be skeleton or summary")
    return mode


def turn_embed_text(messages: list[dict[str, Any]], mode: str | None = None) -> str:
    """The text a turn's vector is made from: the skeleton's first EMBED_CHARS characters.
    The `summary` mode is not implemented yet and falls back to the skeleton."""
    if embed_mode(mode) == "summary":
        logger.warning("PROJECT_MEMORY_TURN_EMBED_MODE=summary is not implemented; using skeleton")
    return turn_skeleton(messages)[:EMBED_CHARS]
