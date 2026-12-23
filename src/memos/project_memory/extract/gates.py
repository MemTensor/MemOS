"""Shared chatter screening and post-extraction experience checks."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_memory.add_evidence import text_at
from memos.project_memory.judge import answered_yes, noul
from memos.project_memory.types import EXTRACT_CARD_FIELDS


if TYPE_CHECKING:
    from collections.abc import Callable

    from memos.project_memory.judge import Answer


EXPERIENCE_SCOPE = "episode.gate.experience"
CHATTER_SCOPE = "episode.chatter"
CHATTER_LIMIT = 800

# Only chatter, thanks, acknowledgement and sign-off: nothing worth recording.
CHATTER_QUESTION = (
    "Does this conversation consist solely of greetings, thanks, acknowledgements or farewells, "
    "with no member conclusions, agreed practices, reusable lessons or verifiable progress?"
)

# Successful execution has already been checked against the Episode.
USABLE_QUESTION = (
    "`drafts` 里 id 为 `{draft_id}` 的经验卡，是否给出了下次遇到同类问题时能直接执行的具体做法？结合本条草稿的 card、quote、message 和 context 判断。"
    "仅凭卡片能选对做法、执行并判断结果，且材料无明显矛盾，答 yes。"
    "卡片本身缺少必要条件、参数、操作顺序或验收依据，导致无法照做或判断结果时，答 no。"
    "步骤写反、补入误导性操作或限制、仅有过程或空泛建议、无依据的猜测或仅有笔记自述，也答 no。"
    "材料明确显示验证无关、结论矛盾或信号错误时，同样答 no。"
    "仅因所给原文或上下文不完整，无法判断卡片是否可复用时，答 unsure。"
    "验证可来自另一条消息。"
    "先前有失败或省略非关键细节本身不扣分。"
    "不重判准入或重算失败次数。"
)

_QUESTION_CHARS = 800
WHY_QUESTION = (
    "草稿 {draft_id} 的 why 是否概括了该条引文、同一消息或已核实上下文中明确说明的原因或取舍？"
    "只重复症状或失败经过、从现象倒推原因、没有明确依据时答 no。"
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


def experience_state(drafts: list[dict], sources: list[dict]) -> dict[str, Any]:
    messages = {str(row["message_id"]): row for row in sources}
    rows = []
    for draft in drafts:
        card = draft.get("card") or {}
        item = {
            "id": draft["draft_id"],
            "content": (draft.get("content") or "")[:400],
            "card": {k: card[k] for k in EXTRACT_CARD_FIELDS if card.get(k) not in (None, "")},
        }
        # Only expose the source of this draft and the spans already resolved by S2.
        item["quote"] = draft["quote"]
        item["message"] = draft["message_text"][:_QUESTION_CHARS]
        context = []
        for ref in draft.get("context_refs", []):
            source = messages.get(ref["message_id"])
            if source:
                text = text_at(source, ref["source_path"]) or ""
                context.append(text[ref["start"] : ref["end"]])
        item["context"] = context
        rows.append(item)
    return {"drafts": rows}


def experience_questions(drafts: list[dict]) -> dict[str, dict[str, Any]]:
    """Judge card usability and optional explanations independently in the same call."""
    questions = {}
    for draft in drafts:
        key = draft["draft_id"]
        questions[f"usable:{key}"] = noul(USABLE_QUESTION.format(draft_id=key))
        if (draft.get("card") or {}).get("why"):
            questions[f"why:{key}"] = noul(WHY_QUESTION.format(draft_id=key))
    return questions


def keeps_experience(answers: dict[str, Answer], draft: dict) -> bool:
    """An explicit no drops the card; unsure leaves it unchanged."""
    return answered_yes(answers, f"usable:{draft['draft_id']}", default=True)
