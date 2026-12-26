"""Cheap checks for unambiguous artifacts. Timeline extraction checks prose and meaning."""

from __future__ import annotations

import re

from memos.project_memory._input_language import INPUT_PATTERNS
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
_REJECTED_PROPOSAL = re.compile(INPUT_PATTERNS["rejected_proposal"], re.I)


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
_CONDITION = re.compile(INPUT_PATTERNS["condition"], re.I)
_REPORTED = re.compile(INPUT_PATTERNS["reported"], re.I)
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


# A confirmed revision can use the same decision verb as a conditional action.
# Only accept the quoted subject and change, allowing omission of the previous value.
_CONFIRMED = re.compile(INPUT_PATTERNS["confirmed_decision"])
_REVISION = re.compile(INPUT_PATTERNS["revision"])


def _confirmed_revision(draft: dict, before: str, after: str) -> bool:
    if draft.get("origin") != "member":
        return False
    parts = _CONFIRMED.split(draft["quote"], maxsplit=1)
    if len(parts) != 2 or _CONDITION.search(before + "".join(parts) + after):
        return False
    source = _REVISION.fullmatch(parts[1].strip().rstrip("。"))
    report = _REVISION.fullmatch(draft["content"].strip().rstrip("。"))
    if not source or not report:
        return False
    return (
        source["subject"] == report["subject"]
        and source["change"] == report["change"]
        and report["old"] in (None, source["old"])
    )


def _conditional_only(draft: dict) -> bool:
    before, after = quote_context(draft)
    if not _CONDITION.search(before + draft["quote"] + after):
        return False
    if _confirmed_revision(draft, before, after):
        return False
    # Completing a report or failing three times in a row does not establish a pause.
    # Look for the claimed action in a separate factual clause.
    action = re.search(INPUT_PATTERNS["completed_action"], draft["content"])
    clauses = _CLAUSE_BREAK.split(draft["quote"])
    for index, clause in enumerate(clauses):
        if not _REPORTED.search(clause):
            continue
        # Include a clipped "if" in "if the release has paused", but never use text outside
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
    if re.search(INPUT_PATTERNS["decision_statement"], text, re.I):
        return "timeline_repeats_decision"
    if _conditional_only(draft):
        return "timeline_conditional_rule"
    return None
