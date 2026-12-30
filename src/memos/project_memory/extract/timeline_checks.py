"""Select user language samples for Timeline, Topic and Experience prompts."""

from __future__ import annotations

import re

from memos.project_memory import config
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


def _artifact(text: str) -> bool:
    return bool(
        _CODE.match(text)
        or (text.startswith(("{", "[")) and text.endswith(("}", "]")))
        or not any(char.isalpha() for char in text)
    )


def _prose_sample(row: dict) -> str:
    text = _NON_PROSE.sub(" ", row.get("content") or "")
    prose = " ".join(line.strip() for line in text.splitlines() if not _artifact(line.strip()))
    return prose[: config.USER_LANGUAGE_SAMPLE_CHARS].strip()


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
