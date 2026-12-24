"""Match Timeline literals as written, keeping versions separate from quantities."""

from __future__ import annotations

import re

from memos.project_memory.add_evidence import unwitnessed_tokens


VERSION = re.compile(
    r"(?<![A-Za-z0-9_./-])[vV][0-9]+(?:[.][0-9]+)+(?![A-Za-z0-9_/-]|[.][A-Za-z0-9])"
)

# Keep punctuation inside a quantity. In particular, the individual digits of
# a version, date, range or exponent cannot witness an unrelated count.
_LITERAL = re.compile(
    r"(?<![A-Za-z0-9_])(?:"
    r"(?P<path>[A-Za-z_][\w.-]*/[\w./-]+)|"
    r"(?P<version>[vV]\d+(?:\.\d+)+)|"
    r"(?P<words>负?百分之[零一二三四五六七八九十百千万两点\d]+"
    r"|[零一二三四五六七八九十百千万点]{1,24}パーセント"
    r"|(?i:(?:minus |negative )?[a-zÀ-ÿ-]+(?: +point +[a-z-]+)? +(?:per ?cent|pour cent|por ciento|prozent)\b))|"
    r"(?P<number>(?:[+＋−－负%％$€£¥₹-]|(?i:minus |negative ))?"
    r"(?:\d+(?:[.．,٫٬:/–~至-]\d+|[%％][-–]\d+)*|\.\d+)"
    r"(?:[eE][+-]?\d+)?)"
    r"(?:[ \t\u00a0\u202f]*(?P<unit>[%％٪‰‱]|[kKMGT]i?[Bb](?:ps|/s)?|ms|s|"
    r"(?i:per ?cent|pour cent|por ciento|prozent|seconds?|milliseconds?)|"
    r"毫秒|秒|分钟|小时|天|日|月|年|万|亿|パーセント|퍼센트|प्रतिशत)(?![A-Za-z]))?"
    r")"
)


def _values(text: str) -> set[str]:
    result = set()
    for match in _LITERAL.finditer(text):
        if match["path"]:
            continue  # Path boundaries are checked by unwitnessed_tokens.
        if number := match["number"]:
            # Retain the existing tolerance for 1.0 and 1, and 500 ms and 500ms.
            number = re.sub(r"^([0-9]+)\.0+$", r"\1", number)
            result.add(number + (match["unit"] or ""))
        else:
            result.add(match[0])
    return result


def unsupported_values(content: str, evidence: str) -> list[str]:
    """Check identifiers and paths independently of the reported values."""
    missing = unwitnessed_tokens(content, evidence, check_numbers=False)
    return sorted(missing | (_values(content) - _values(evidence)))


def supported_repair(content: str, quote: str, original: str) -> bool:
    """A repair has no message context. Reuse only the original verified label."""
    versions = list(VERSION.finditer(content))
    checked = VERSION.search(original)
    if (
        len(versions) == 1
        and checked
        and checked.span() == versions[0].span()
        and original.startswith(content[: checked.end()])
    ):
        # Only the version and an optional project code may come from the
        # unchanged prefix. Never exempt other quantities before the version.
        prefix = content[: versions[0].end()]
        if not _values(prefix) - {versions[0][0]}:
            quote += "\n" + prefix
    return not unsupported_values(content, quote)
