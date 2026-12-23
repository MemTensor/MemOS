"""Cheap checks for unambiguous artifacts. Timeline extraction checks prose and meaning."""

from __future__ import annotations

import re

from memos.project_memory.add_evidence import message_witnesses


_CODE = re.compile(
    r"^(?:```|~~~|(?:async\s+)?def\s+\w+\s*\(|(?:class|function)\s+\w+\s*[:({]"
    r"|(?:git|pytest|npm|pip|curl|docker)\s+[-a-z0-9]+(?:\s+[-./a-z0-9]+)*$"
    r"|select\s+.+\s+from\s+|\d+\s+(?:passed|failed)\b"
    r"|[\w.]+\s*=(?!=)|[\w.]+\([^\n]*\);?$|[\w.-]+:\s*[\w.-]+$"
    r"|(?:[\w.-]+/)+[\w.-]+$|[\w.-]+\.[a-z0-9]+$)",
    re.IGNORECASE,
)
_NON_PROSE = re.compile(r"```.*?(?:```|$)|~~~.*?(?:~~~|$)|`[^`]*`|https?://\S+", re.S)
_REJECTED_PROPOSAL = re.compile(
    r"^[^，,。.!！;；]*(?:(?:方案|提案|建议)(?:已被|被|已)?(?:不予采纳|不采纳|不采用|否决|拒绝)"
    r"|\b(?:proposal|suggestion) (?:was |is |has been )?(?:rejected|declined|not adopted))$",
    re.I,
)


def _artifact(text: str) -> bool:
    return bool(
        _CODE.match(text)
        or (text.startswith(("{", "[")) and text.endswith(("}", "]")))
        or not any(char.isalpha() for char in text)
    )


def _prose_sample(row: dict) -> str:
    text = _NON_PROSE.sub(" ", row.get("content") or "")
    prose = " ".join(line.strip() for line in text.splitlines() if not _artifact(line.strip()))
    return prose[:120].strip()


def latest_user_sample(messages: list[dict]) -> str:
    """Give Topic models a short user excerpt without inferring a language from its script."""
    for row in reversed(messages):
        if row["role"] in ("user", "member") and (sample := _prose_sample(row)):
            return sample
    return ""


def language_samples(messages: list[dict]) -> dict[str, str]:
    """Match each Timeline source to its user's prose within this Episode."""
    members = message_witnesses(messages)
    samples: dict[str, str] = {}
    previous = ""
    for row in messages:
        if row["role"] not in ("user", "member"):
            continue
        previous = _prose_sample(row) or previous
        samples[str(row["message_id"])] = previous
    return {mid: samples[str(member["message_id"])] for mid, member in members.items()}


# A clipped quote can hide both the decision verb and the condition governing the action.
_CONDITION = re.compile(
    r"如果|假如|假设|一旦|若(?!干)|只要|除非|(?:失败|超时|异常|不通过|超限)(?:时|则|就)"
    r"|连续\s*[一二三四五六七八九十两\d]+\s*次[^，,。！？；;\n]{0,12}失败(?=暂停|停止|中止|回滚|切换)"
    r"|(?<![按照依])(?:决定|约定|规定)(?=[^，,。！？；;\s])|规则[：:]"
    r"|\b(?:if|unless|whenever|in case of|decided|agreed)\b",
    re.I,
)
_REPORTED = re.compile(r"已|了$|\b(?:was|were|has been|have been)\b", re.I)
_CLAUSE_BREAK = re.compile(r"[，,。！？!?；;\n]")


def quote_context(draft: dict) -> tuple[str, str]:
    """Recover qualifiers around the verified span, without borrowing adjacent reports."""
    refs = draft.get("source_refs")
    text = draft.get("message_text")
    if not refs or not text:
        return "", ""
    start, end = refs[0]["start"], refs[0]["end"]
    before = re.split(r"[。！？!?；;\n]|\.\s", text[max(0, start - 200) : start])[-1]
    after = re.split(r"[。！？!?；;，,\n]|\.\s", text[end : end + 200], maxsplit=1)[0]
    return before, after


def _conditional_only(draft: dict) -> bool:
    before, after = quote_context(draft)
    if not _CONDITION.search(before + draft["quote"] + after):
        return False
    # A mixed quote can also report a real result. "报表已完成" or "已连续三次失败"
    # cannot witness "已暂停": look for the claimed action in a separate factual clause.
    action = re.search(r"已(?:经)?([\u4e00-\u9fff]{2})", draft["content"])
    clauses = _CLAUSE_BREAK.split(draft["quote"])
    for index, clause in enumerate(clauses):
        if not _REPORTED.search(clause):
            continue
        # Include a clipped "若" in "若发布已暂停", but never use text outside
        # the quote to supply the result itself.
        prefix = _CLAUSE_BREAK.split(before)[-1] if index == 0 else ""
        suffix = after if index == len(clauses) - 1 else ""
        if _CONDITION.search(prefix + clause + suffix):
            continue
        if not action or action[1] in clause:
            return False
    return True


def invalid_content(draft: dict) -> str | None:
    content, quote = draft["content"], draft["quote"]
    text = content.strip()
    if _artifact(quote.strip()):
        return "timeline_not_a_report"
    if _artifact(text) or re.fullmatch(r".+[,，]\s*\d{1,2}:\d\d", text):
        return "timeline_not_a_sentence"
    if _REJECTED_PROPOSAL.fullmatch(text.rstrip("。.!！")):
        return "timeline_repeats_decision"
    if re.search(r"^(?:.{0,15}已)?(?:决定|决议|敲定|确定采用)|^(?:we )?decided to\b", text, re.I):
        return "timeline_repeats_decision"
    if _conditional_only(draft):
        return "timeline_conditional_rule"
    return None
