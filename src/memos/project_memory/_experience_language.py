"""Extract a short user language sample while preserving the original evidence."""

from __future__ import annotations

import re


# Ignore fenced code, common log/stack frames and technical tokens in the language sample.
_FENCE = re.compile(r"^\s*(~{3,}|`{3,})")
_DIAGNOSTIC = re.compile(
    r'^\s*(?:Traceback \(|File ".+", line \d+|at \S+ .*:\d+|Caused by:|'
    r"\[?\d{4}-\d\d-\d\d[ T]\d\d:|"
    r"\[?(?:DEBUG|INFO|WARN(?:ING)?|ERROR|FATAL|TRACE)\b)"
)
_TECHNICAL = re.compile(
    r"`[^`\n]+`|https?://\S+|\[experience_note [^\]]+\]|"
    r"(?<![A-Za-z0-9_.~-])(?:"
    r"[A-Za-z0-9_.]*(?:Error|Exception):.*|"
    r"(?:[A-Za-z]:)?[A-Za-z0-9_.~-]*[/\\][A-Za-z0-9_.~/\\:-]+|"
    r"[A-Za-z0-9]+(?:[_.-][A-Za-z0-9]+)+|[a-z]+[A-Z][a-zA-Z0-9]*)"
)


def _prose(text: str | None) -> str:
    lines = []
    fence = None
    for line in (text or "").splitlines():
        if match := _FENCE.match(line):
            marker = match[1]
            if not fence:
                fence = marker
            elif marker.startswith(fence):
                fence = None
            continue
        if fence or _DIAGNOSTIC.match(line):
            continue
        cleaned = _TECHNICAL.sub(" ", line).strip()
        if any(char.isalpha() for char in cleaned):
            lines.append(cleaned)
    return "\n".join(lines)


def user_sample(rows: list[dict]) -> str:
    """Give the writer a bounded user excerpt, never an inferred language label."""
    from .extract.timeline_checks import latest_user_sample

    for row in reversed(rows):
        if row["role"] in ("user", "member"):
            prose = _prose(row.get("content"))
            if sample := latest_user_sample([{"role": row["role"], "content": prose}]):
                return sample
    return ""
