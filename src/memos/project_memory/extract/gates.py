"""S2 的三道准入：窗口是否闲聊、decision 可否入库、experience 卡是否可用。

全部走 Jev（`SCOPE_GROUP` 的 chatter / gate.* 分组）。没有 Jev 或 Jev 故障时按各组的回退策略
继续：chatter 视为非闲聊（继续抽取），decision / experience 保留草稿，宁可多花一次大模型，
也不在模型不可用时丢掉结论。

题目按草稿 id 编号，材料统一放在 `state` 里（一次请求判完这一批），所以每道题都能看到自己
那条草稿；只给题号不给材料，Jev 无从判断。

`hub.judge` 是唯一调用入口；测试替身没有 judge 时调用方按「保留」处理。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_memory.add_evidence import text_at
from memos.project_memory.decision_evidence import supporting_quotes
from memos.project_memory.decision_prompts import GATE_QUESTIONS
from memos.project_memory.extract.timeline_checks import quote_context
from memos.project_memory.judge import answered_yes, noul
from memos.project_memory.types import EXTRACT_CARD_FIELDS


if TYPE_CHECKING:
    from collections.abc import Callable

    from memos.project_memory.judge import Answer


CHATTER_SCOPE = "episode.chatter"
DECISION_SCOPE = "episode.gate.decision"
EXPERIENCE_SCOPE = "episode.gate.experience"
TIMELINE_SCOPE = "episode.gate.timeline"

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
            {"role": row.get("role") or "", "content": (row.get("content") or "")[:_QUESTION_CHARS]}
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


def _agent_quotes(draft: dict) -> list[str]:
    """Show verified adoption proposals alongside this Episode's explicit citations."""
    citations = [
        item.get("quote") or ""
        for item in draft.get("agent_citations") or []
        if isinstance(item, dict)
    ]
    if draft.get("origin") != "adopted":
        return [text[:400] for text in citations[:4]]
    # Only _draft's resolved assistant spans belong here. The member acceptance and
    # reason quotes in the same evidence list are not Agent proposals.
    proposals = [
        item["quote"]
        for item in draft.get("evidence") or []
        if item.get("kind") == "assistant_proposal" and item.get("quote")
    ]
    return list(dict.fromkeys(proposals + citations))


def decision_state(drafts: list[dict]) -> dict[str, Any]:
    # Review the complete length-limited Decision, including trailing exceptions.
    return {
        "drafts": [
            {
                "id": draft["draft_id"],
                "quote": (draft.get("quote") or "")[:_QUESTION_CHARS],
                "content": draft.get("content") or "",
                "origin": draft.get("origin") or "member",
                "source_message": draft.get("message_text") or draft.get("quote"),
                **(
                    {"supporting_sources": supporting_quotes(draft)}
                    if draft.get("supporting_sources")
                    else {}
                ),
                "author_name": draft.get("author_name"),
                "author_role": draft.get("author_role"),
                "agent_quotes": _agent_quotes(draft),
            }
            for draft in drafts
        ]
    }


def decision_questions(drafts: list[dict]) -> dict[str, dict[str, Any]]:
    return {
        f"{key}:{draft['draft_id']}": noul(text.format(draft_id=draft["draft_id"]))
        for draft in drafts
        for key, text in GATE_QUESTIONS.items()
    }


def drop_decision(answers: dict[str, Answer], draft: dict) -> str | None:
    """The reason a decision draft does not enter memory, or None to keep it."""
    draft_id = draft["draft_id"]
    if answered_yes(answers, f"temporary:{draft_id}", default=False):
        return "temporary_instruction"
    if answered_yes(answers, f"preference:{draft_id}", default=False):
        return "preference"
    # A rewrite or adoption needs affirmative support from the statement judge.
    verbatim = draft.get("origin") != "adopted" and draft.get("content") == draft.get("quote")
    if not answered_yes(answers, f"statement:{draft_id}", default=verbatim):
        return "not_a_decision_statement"
    return None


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


# A progress entry is a change someone made, not a fact the Agent read.
TIMELINE_QUESTION = """Consider only draft `{draft_id}` in drafts. Does content use the
language of the user's input as shown by the wording and grammar of user_language_sample?
Ignore the language of quote, technical identifiers and proper names. Shared characters
alone do not establish a language match. Answer no if the prose is in the wrong language.
Does it naturally describe an actual change to a
deliverable or task in object + action form, supported by quote?
Check before_quote and after_quote for omitted conditions. Context may qualify the quote
but cannot replace evidence. A rule, hypothetical result or reached threshold alone does
not prove execution. A conditional decision to pause cannot establish an actual pause.
A completed first draft, formal review, PR submission or effective partial pause may qualify.
Answer no for decisions, adoptions, rejected proposals, superseded values or restated rules
without independent execution evidence.
A separate delivery on the same object may qualify. Answer no if the claim overstates a partial result
or only reports a time, code, command, log, parsed data, plan, observation or routine operation.
Answer unsure if evidence is insufficient."""


def timeline_state(drafts: list[dict], samples: dict[str, str] | None = None) -> dict[str, Any]:
    rows = []
    for draft in drafts:
        before, after = quote_context(draft)
        rows.append(
            {
                "id": draft["draft_id"],
                "user_language_sample": (samples or {}).get(draft["draft_id"], ""),
                "content": (draft.get("content") or "")[:400],
                "quote": (draft.get("quote") or "")[:_QUESTION_CHARS],
                "before_quote": before,
                "after_quote": after,
            }
        )
    return {"drafts": rows}


def timeline_questions(drafts: list[dict]) -> dict[str, dict[str, Any]]:
    return {
        f"state_change:{draft['draft_id']}": noul(
            TIMELINE_QUESTION.format(draft_id=draft["draft_id"])
        )
        for draft in drafts
    }


def drop_timeline(answers: dict[str, Answer], draft: dict) -> bool:
    """An uncertain verdict is insufficient evidence of progress."""
    answer = answers.get(f"state_change:{draft['draft_id']}")
    return answer is None or not answer.is_yes
