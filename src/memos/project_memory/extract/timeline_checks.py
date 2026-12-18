"""Cheap checks for unambiguous artifacts. The Timeline judge checks prose and meaning."""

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
_CJK = re.compile(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]")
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


def language_samples(messages: list[dict]) -> dict[str, str]:
    """Use the source's member, even when the Agent reports in another language.
    Keep short samples local to extraction. Only fall back within this Episode."""
    members = message_witnesses(messages)
    samples: dict[str, str] = {}
    previous = ""
    for row in messages:
        if row["role"] not in ("user", "member"):
            continue
        text = _NON_PROSE.sub(" ", row.get("content") or "")
        prose = " ".join(line.strip() for line in text.splitlines() if not _artifact(line.strip()))
        previous = prose[:120] or previous
        samples[str(row["message_id"])] = previous
    return {mid: samples[str(member["message_id"])] for mid, member in members.items()}


def invalid_content(content: str, sample: str, quote: str) -> str | None:
    text = content.strip()
    if _artifact(quote.strip()):
        return "timeline_not_a_report"
    if _artifact(text) or re.fullmatch(r".+[,，]\s*\d{1,2}:\d\d", text):
        return "timeline_not_a_sentence"
    if _REJECTED_PROPOSAL.fullmatch(text.rstrip("。.!！")):
        return "timeline_repeats_decision"
    if re.search(r"^(?:.{0,15}已)?(?:决定|决议|敲定|确定采用)|^(?:we )?decided to\b", text, re.I):
        return "timeline_repeats_decision"
    # Scripts catch obvious mismatches only. The judge distinguishes e.g. French from English.
    if sample and bool(_CJK.search(sample)) != bool(_CJK.search(_NON_PROSE.sub(" ", text))):
        return "timeline_language_mismatch"
    return None
