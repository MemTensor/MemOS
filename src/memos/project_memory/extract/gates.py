"""Shared chatter screening and post-extraction experience checks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_memory.add_evidence import text_at
from memos.project_memory.judge import noul


if TYPE_CHECKING:
    from collections.abc import Callable


CHATTER_SCOPE = "episode.chatter"
CHATTER_LIMIT = 800

# Only chatter, thanks, acknowledgement and sign-off: nothing worth recording.
CHATTER_QUESTION = (
    "Does this conversation consist solely of greetings, thanks, acknowledgements or farewells, "
    "with no member conclusions, agreed practices, reusable lessons or verifiable progress?"
)


def chatter_state(rows: list[dict]) -> dict[str, Any]:
    return {
        "messages": [
            {"role": row.get("role") or "", "content": (row.get("content") or "")[:CHATTER_LIMIT]}
            for row in rows
            if row.get("role") != "system"
        ]
    }


def chatter(judge: Callable | None, rows: list[dict]) -> bool:
    """Whether one window holds nothing worth extracting. Only an explicit yes counts."""
    state = chatter_state(rows)
    if judge is None or not state["messages"]:
        return False
    answers = judge(CHATTER_SCOPE, state, {"chatter": noul(CHATTER_QUESTION)})
    answer = answers.get("chatter")
    return answer is not None and answer.is_yes


def experience_context(draft: dict, messages: dict[str, dict]) -> list[str]:
    """Return only the original spans that passed context verification for this draft."""
    context = []
    for ref in draft.get("context_refs", []):
        source = messages.get(ref["message_id"])
        if source:
            text = text_at(source, ref["source_path"]) or ""
            context.append(text[ref["start"] : ref["end"]])
    return context
