"""规则判不了的几处核验，交给模型。

路径归一和引号归一由 `add_evidence` 的规则完成；这里处理规则做不到的：模型的引文和原文措辞
不同、content 里出现了见证材料没有的取值、经验卡说的验证结果是否真被本段执行结果支持。
这些题目要读整条消息、综合多段文本，scope 按草稿 kind 分开，由 `judge.SCOPE_GROUP` 决定
走哪一组 Jev；Jev 不可用时按该组策略回退。

`hub.judge` 是唯一的调用入口；测试替身没有 judge 时调用方退回规则结论。
"""

from __future__ import annotations

from bisect import bisect_right
from difflib import SequenceMatcher
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from memos.project_memory import decision_prompts
from memos.project_memory.add_evidence import OMISSION, field_texts, source_ref
from memos.project_memory.config import all_decisions
from memos.project_memory.judge import answered_yes, noul


if TYPE_CHECKING:
    from collections.abc import Callable


_QUOTE_SCOPE = "episode.quote.semantic"
_CONTENT_SCOPE = "episode.content.witnessed"
WITNESS_CHARS = 4000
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
请核对本条做法、适用条件和实际结果。只有对应的执行结果或明确确认才能作证。
无关测试、未执行的建议、经验笔记里的自述均不算。失败结果不能证明修复有效。用户确认须有用户原话。"""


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
        {"content": content[:800], "witness": witness[:WITNESS_CHARS]},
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


_WINDOW = 16
_CONTEXT_CHARS = 6000


def _validation_context(
    validations: dict[str, dict], sources: list[tuple[str, str, str]]
) -> list[dict]:
    """Locate each claim by unique fragments, then share the context budget across the batch."""
    # A newline separates fields and cannot occur inside a whitespace-normalized fragment.
    lines = [" ".join(text.split()) for _, _, text in sources]
    corpus = "\n".join(lines)
    starts = []
    offset = 0
    for line in lines:
        starts.append(offset)
        offset += len(line) + 1

    ranges = []
    allowance = _CONTEXT_CHARS // len(validations)
    for key, card in validations.items():
        claim = " ".join(card["validation"].split())
        fragments = {
            part[i : i + _WINDOW]
            for part in (piece.strip() for piece in claim.split(OMISSION))
            if part
            for i in range(max(1, len(part) - _WINDOW + 1))
        }
        hits: dict[str, list[int]] = {}
        for fragment in fragments:
            pos = corpus.find(fragment)
            if pos < 0 or corpus.find(fragment, pos + 1) >= 0:
                continue
            mid = sources[bisect_right(starts, pos) - 1][0]
            hits.setdefault(mid, []).append(pos)
        best = max(map(len, hits.values()), default=0)
        winners = [sorted(points) for points in hits.values() if len(points) == best]
        for points in winners or [[0]]:
            # A single tool response may have the command and result far apart.
            centers = [points[0]]
            for prev, pos in pairwise(points):
                if pos - prev > _WINDOW:
                    centers.append(pos)
            size = allowance // max(1, len(winners)) // len(centers)
            for center in centers:
                start = max(0, min(center - size // 2, len(corpus) - size))
                ranges.append((start, start + size, key))

    # Keep the draft association even when two windows share the same excerpt.
    excerpts = []
    end = -1
    for left, right, key in sorted(ranges):
        if left > end:
            excerpts.append({"draft_ids": [key], "text": corpus[left:right], "offset": left})
        else:
            last = excerpts[-1]
            if key not in last["draft_ids"]:
                last["draft_ids"].append(key)
            last["text"] += corpus[end:right]
        end = max(end, right)
    for excerpt in excerpts:
        start = min(len(corpus), excerpt.pop("offset"))
        first = bisect_right(starts, start) - 1
        count = excerpt["text"].count("\n") + 1
        excerpt["line_roles"] = [role for _, role, _ in sources[first : first + count]]
    return excerpts


def validation_witnessed_many(
    judge: Callable, validations: dict[str, dict], sources: list[tuple[str, str, str]]
) -> dict[str, bool]:
    """Ask once for unmatched results only, with the relevant operations and outcomes."""
    if not validations or not sources:
        return dict.fromkeys(validations, False)
    questions = {
        f"witnessed:{key}": noul(
            _VALIDATION_QUESTION.format(validation=card["validation"])
            + f" 只核对 draft_ids 包含 {key} 的材料。结果是否支持本条做法及其所述结果？"
            + f" 做法：{card.get('apply_steps') or ''}。条件：{card.get('apply_conditions') or ''}。"
            + f" 声明状态：{card.get('status') or ''}。来源：{card.get('signal') or ''}。"
        )
        for key, card in validations.items()
    }
    context = _validation_context(validations, sources)
    answers = judge(_VALIDATION_SCOPE, {"episode": context}, questions)
    return {key: answered_yes(answers, f"witnessed:{key}", default=False) for key in validations}
