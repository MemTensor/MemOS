"""Optional chatter screening shared by all extraction tasks in a window."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_memory import config
from memos.project_memory.judge import noul


if TYPE_CHECKING:
    from collections.abc import Callable


CHATTER_SCOPE = "episode.chatter"
CHATTER_LIMIT = config.CHATTER_CHARS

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
