"""Rule-based evidence checks and experience-specific review of unmatched evidence."""

from __future__ import annotations

import re

from bisect import bisect_right
from decimal import Decimal
from difflib import SequenceMatcher
from itertools import pairwise
from typing import TYPE_CHECKING, Any

from memos.project_memory.add_evidence import OMISSION, field_texts, source_ref, unwitnessed_tokens
from memos.project_memory.judge import answered_yes, noul


if TYPE_CHECKING:
    from collections.abc import Callable


# Match whole compound literals. Matching fragments independently lets a model
# recombine unrelated dates, version numbers, or ratios into a new value.
_LITERAL = re.compile(
    r"(?<![A-Za-z0-9_])(?:\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?|"
    r"\d+(?:\.\d+){2,}|\d+[:/]\d+|"
    r"\d+(?:\.\d+)?(?:[ -]*(?:[kKMGT]i?[bB](?:ps)?|%|milliseconds?|ms|seconds?|minutes?|hours?|s|毫秒|秒|分钟|小时)(?![a-zA-Z]))?)"
)
_DURATION = re.compile(
    r"(\d+(?:\.\d+)?)[ -]*(milliseconds?|ms|seconds?|s|minutes?|hours?|毫秒|秒|分钟|小时)"
)
# Only a whole, unnamed scalar edit requires a separate source. Named edits
# and quotes that include the antecedent stay on the ordinary evidence path.
_REFERENCE_EDIT = re.compile(
    r"(?:(?:把|将)?(?:那个|这个|该|此|这项|那项)(?:上限|下限|阈值|限制|数值|值|threshold|limit)?"
    r"(?:改为|改成|调整为|调整到|设为|设成|调到|提高到|降低到)|"
    r"(?:set|change|raise|lower|increase|reduce|adjust)"
    r"(?:it|(?:this|that|the)(?:limit|threshold|cap|maximum|minimum))to)",
    re.I,
)
_TIMEOUT_SETTING = re.compile(
    r"(?:超时(?:时间|时长)?(?:上限|下限)?(?:改为|改成|设为|设置为|定为|调整为|为|[=:：])?|"
    r"\btime[- ]?out(?:\s+(?:limit|value))?(?:\s+(?:to|is|of))?\s*[=:]?)\s*$",
    re.I,
)
_UNRESOLVED_CONDITION = re.compile(
    r"(?:前面|之前|此前|先前|上文|上述|刚才)(?:已|所)?(?:约定|商定|讨论|提到|说好|确定|提及)?的?"
    r"(?:前提条件|条件|前提)(?:满足|成立|达成|时|后|下|才能|方可|[。，]|$)|"
    r"\b(?:previously|earlier) (?:agreed|discussed|mentioned) (?:prerequisites?|conditions?)\b",
    re.I,
)
_SCALE = {
    "millisecond": 1,
    "ms": 1,
    "毫秒": 1,
    "s": 1000,
    "second": 1000,
    "秒": 1000,
    "minute": 60000,
    "分钟": 60000,
    "hour": 3600000,
    "小时": 3600000,
}


def _literal(token: str) -> str:
    if match := _DURATION.fullmatch(token):
        unit = match[2]
        scale = _SCALE[unit] if unit in _SCALE else _SCALE[unit.removesuffix("s")]
        milliseconds = Decimal(match[1]) * scale
        return f"{milliseconds.normalize():f}ms"
    if re.fullmatch(r"\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?", token):
        return "-".join(str(int(v)) for v in re.findall(r"\d+", token))
    return token.replace(" ", "")


def unresolved_condition(quote: str) -> bool:
    """An absent prerequisite cannot be inferred from a reference to a prior agreement."""
    # A longer quote may itself spell out the prerequisite in another clause.
    if re.search(r"[，,；;:：。.!！?？]", quote.strip().rstrip("。.!！")):
        return False
    return bool(_UNRESOLVED_CONDITION.search(quote))


def incomplete_edit(quote: str) -> str | None:
    """Identify a bare reference or a timeout assignment without a unit."""
    text = quote.strip(" 。.!！").strip()
    values = list(_LITERAL.finditer(text))
    if len(values) != 1 or values[0].end() != len(text):
        return None
    prefix = text[: values[0].start()]
    value = values[0].group()
    if _REFERENCE_EDIT.fullmatch("".join(prefix.split())):
        return value
    if re.fullmatch(r"\d+(?:\.\d+)?", value) and _TIMEOUT_SETTING.search(prefix):
        return value
    return None


def inherits_duration(value: str, previous: str, missing: list[str]) -> bool:
    """Allow only the exact new number with the single cited duration's unit."""
    prior = _LITERAL.findall(previous)
    if len(prior) != 1 or len(missing) != 1:
        return False
    old = _DURATION.fullmatch(prior[0])
    new = _DURATION.fullmatch(missing[0])
    return bool(
        old and new and value == new[1] and _literal(value + old[2]) == _literal(missing[0])
    )


def unsupported_values(content: str, evidence: str, *, space_decision: bool) -> list[str]:
    """Require evidence for each numeric literal, allowing known equivalent forms."""
    missing = unwitnessed_tokens(content, evidence, check_numbers=not space_decision)
    if space_decision:
        # Common fractional durations are equivalent to their literal restatement.
        evidence = re.sub(r"(?i)half(?: a| an)?[ -](minute|hour|second)\b", r"0.5 \1", evidence)
        evidence = re.sub(r"半(分钟|小时|秒)", r"0.5 \1", evidence)
        supported = {_literal(v) for v in _LITERAL.findall(evidence)}
        missing.update(v for v in _LITERAL.findall(content) if _literal(v) not in supported)
    return sorted(missing)


_QUOTE_SCOPE = "episode.quote.semantic.experience"
_CONTENT_SCOPE = "episode.content.witnessed.experience"
_VALIDATION_SCOPE = "episode.experience.validation"

_QUOTE_QUESTION = """Does the supplied message express the meaning of the following quote?
Allow differences in wording, punctuation and word order if the substance is the same.
Quote: {quote}"""

_CONTENT_QUESTION = """The conclusion includes values absent from the literal evidence: {missing}.
Does the evidence support them? Accept equivalent forms such as 500ms and 500 ms, 1.0 and 1,
or full-width and half-width punctuation.
Conclusion: {content}"""

_VALIDATION_QUESTION = """经验卡说这次任务得到了这样的验证：{validation}
请核对本条做法、适用条件和实际结果。只有对应的执行结果或明确确认才能作证。
无关测试、未执行的建议、经验笔记里的自述均不算。失败结果不能证明修复有效。用户确认须有用户原话。"""


def quote_meaning(
    judge: Callable | None,
    message: dict,
    quote: str,
    hint: Any | None = None,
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
    questions = {
        "same": noul(_QUOTE_QUESTION.format(quote=quote[:400])),
        "field": {
            "type": "choice",
            "question": "Which field in the material contains the quote?",
            "criteria": {pointer: text[:200] for pointer, text in fields},
        },
    }
    answers = judge(
        _QUOTE_SCOPE,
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
) -> bool:
    """Whether the content's values the rule could not find are still supported by the witness.

    Without a judge the rule's answer stands (`False`), so a deployment with no model keeps
    the episode's own words instead of the unsupported value.
    """
    if judge is None:
        return False
    answers = judge(
        _CONTENT_SCOPE,
        {"content": content[:800], "witness": witness[:4000]},
        {
            "faithful": noul(
                _CONTENT_QUESTION.format(missing=", ".join(missing or []), content=content[:800])
            )
        },
    )
    return answered_yes(answers, "faithful", default=False)


_WINDOW = 16
_CONTEXT_CHARS = 6000


def _validation_context(
    validations: dict[str, dict],
    sources: list[tuple[str, str, str]],
    *,
    budget: int = _CONTEXT_CHARS,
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
    allowance = budget // len(validations)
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
    judge: Callable,
    validations: dict[str, dict],
    sources: dict[str, list[tuple[str, str, str]]],
    success_ids: dict[str, str],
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
    # Keep one call and one budget, but never merge excerpts from distinct result messages.
    groups: dict[str, dict[str, dict]] = {}
    for key, card in validations.items():
        groups.setdefault(success_ids[key], {})[key] = card
    context = []
    for mid, group in groups.items():
        budget = _CONTEXT_CHARS * len(group) // len(validations)
        context.extend(_validation_context(group, sources[mid], budget=budget))
    answers = judge(_VALIDATION_SCOPE, {"episode": context}, questions)
    return {key: answered_yes(answers, f"witnessed:{key}", default=False) for key in validations}
