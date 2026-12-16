"""规则判不了的几处核验，交给模型。

路径归一和引号归一由 `add_evidence` 的规则完成；这里处理规则做不到的：模型的引文和原文措辞
不同、content 里出现了见证材料没有的取值、经验卡说的验证结果是否真被本段执行结果支持。
这些题目要读整条消息、综合多段文本，scope 按草稿 kind 分开，由 `judge.SCOPE_GROUP` 决定
走哪一组 Jev；Jev 不可用时按该组策略回退。

`hub.judge` 是唯一的调用入口；测试替身没有 judge 时调用方退回规则结论。
"""

from __future__ import annotations

from difflib import SequenceMatcher
from typing import TYPE_CHECKING, Any

from memos.project_memory import decision_prompts
from memos.project_memory.add_evidence import field_texts, source_ref
from memos.project_memory.config import all_decisions
from memos.project_memory.judge import answered_yes, noul


if TYPE_CHECKING:
    from collections.abc import Callable


_QUOTE_SCOPE = "episode.quote.semantic"
_CONTENT_SCOPE = "episode.content.witnessed"
_VALIDATION_SCOPE = "episode.experience.validation"

_QUOTE_QUESTION = """材料里给出的消息是否在表达下面这句引文的意思？措辞、标点、语序可以不同，
说的是同一件事就算。引文：{quote}"""

_CONTENT_QUESTION = """结论里出现了见证材料没有直接写出的取值：{missing}。
见证材料是否支持这些取值？同一取值的不同写法算支持，例如 500ms 与 500 ms、1.0 与 1、全角与半角标点。
结论：{content}"""

_TIMELINE_QUOTE_QUESTION = """消息与引文是否报告同一对象、同一阶段和相同范围的结果？只允许不改变事实的表述差异。计划与完成、提交与合并、局部与全部不等价。引文：{quote}"""

_TIMELINE_CONTENT_QUESTION = """结论中需要核对的取值为 {missing}。见证材料是否支持这些值属于该对象的这次结果？只接受相同含义的写法差异。别的对象、历史值、计划值或不同验证范围不能作为依据。
结论：{content}"""

_VALIDATION_QUESTION = """经验卡说这次任务得到了这样的验证：{validation}
本段 Episode 的 Agent 回复或工具输出里是否有这个验证结果？只在经验笔记里提到、没有实际执行结果
记录的不算。"""


def _scope(base: str, kind: str | None) -> str:
    """One scope per draft kind: `SCOPE_GROUP` routes decision / experience / timeline apart."""
    return f"{base}.{kind}" if kind else base


def quote_meaning(
    judge: Callable | None,
    message: dict,
    quote: str,
    hint: Any | None = None,
    kind: str | None = None,
) -> tuple[str, dict] | None:
    """A field and span that carry the quote's meaning when the text differs from it.

    The model first picks the field the quote paraphrases (the body or one attachment), then the
    span is the longest stretch those two texts share. Nothing is guessed without a yes, and a
    shared stretch shorter than a third of the quote is not treated as the same statement.
    """
    if judge is None or not quote.strip():
        return None
    fields = [
        (pointer, text)
        for pointer, text in field_texts(message, hint if isinstance(hint, str) else None)
    ]
    if not fields:
        return None
    question = _TIMELINE_QUOTE_QUESTION if kind == "timeline" else _QUOTE_QUESTION
    decision = kind == "decision" and all_decisions()
    questions = {
        "same": noul(
            decision_prompts.SAME_QUOTE if decision else question.format(quote=quote[:400])
        ),
        "field": {
            "type": "choice",
            "question": decision_prompts.QUOTE_FIELD
            if decision
            else "这句引文出自材料的哪个字段？",
            "criteria": {pointer: text[:200] for pointer, text in fields},
        },
    }
    answers = judge(
        _scope(_QUOTE_SCOPE, kind),
        {
            "message": {pointer: text[:2000] for pointer, text in fields},
            "quote": quote[:400],
        },
        questions,
    )
    if not answered_yes(answers, "same", default=True):
        return None
    chosen = answers.get("field")
    pointer = chosen.value if chosen is not None else ""
    text = next((text for field, text in fields if field == pointer), None)
    if text is None:
        return None
    span = _shared_span(text, quote)
    if span is None:
        return None
    return pointer, source_ref(str(message["message_id"]), pointer, *span)


_SENTENCE_END = "。！？!?;；\n"


def _shared_span(text: str, quote: str) -> tuple[int, int] | None:
    """The sentence the two texts share, when they share enough of it to be the same statement.

    The shared stretch is grown to its sentence: a quote stored as its common middle
    ("成 8 个连接") reads worse than the member's sentence it comes from.
    """
    match = SequenceMatcher(None, text, quote, autojunk=False).find_longest_match(
        0, len(text), 0, len(quote)
    )
    if match.size < max(4, len(quote) // 3):
        return None
    start, end = match.a, match.a + match.size
    while start > 0 and text[start - 1] not in _SENTENCE_END:
        start -= 1
    while end < len(text) and text[end] not in _SENTENCE_END:
        end += 1
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def content_witnessed(
    judge: Callable | None,
    content: str,
    witness: str,
    missing: list[str] | None = None,
    kind: str | None = None,
) -> bool:
    """Whether the content's values the rule could not find are still supported by the witness.

    Without a judge the rule's answer stands (`False`), so a deployment with no model keeps
    the episode's own words instead of the unsupported value.
    """
    if judge is None:
        return False
    question = _TIMELINE_CONTENT_QUESTION if kind == "timeline" else _CONTENT_QUESTION
    answers = judge(
        _scope(_CONTENT_SCOPE, kind),
        {"content": content[:800], "witness": witness[:4000]},
        {
            "faithful": noul(
                decision_prompts.SUPPORTED_VALUES.format(missing=", ".join(missing or []))
                if kind == "decision" and all_decisions()
                else question.format(missing="、".join(missing or []), content=content[:800])
            )
        },
    )
    return answered_yes(answers, "faithful", default=False)


def validation_witnessed(judge: Callable | None, validation: str, episode_text: str) -> bool:
    """Whether the Episode's reply or tool output actually shows the stated validation."""
    if judge is None:
        return False
    answers = judge(
        _VALIDATION_SCOPE,
        {"validation": validation, "episode": episode_text[:6000]},
        {"witnessed": noul(_VALIDATION_QUESTION.format(validation=validation))},
    )
    return answered_yes(answers, "witnessed", default=False)


def validation_witnessed_many(
    judge: Callable | None, validations: dict[str, str], episode_text: str
) -> dict[str, bool]:
    """Answer several validation questions in one judge call, keyed by their draft id."""
    if judge is None or not validations:
        return dict.fromkeys(validations, False)
    questions = {
        f"witnessed:{key}": noul(_VALIDATION_QUESTION.format(validation=text))
        for key, text in validations.items()
    }
    answers = judge(_VALIDATION_SCOPE, {"episode": episode_text[:6000]}, questions)
    return {key: answered_yes(answers, f"witnessed:{key}", default=False) for key in validations}
