"""Match Timeline literals as written, keeping versions separate from quantities."""

from __future__ import annotations

import re

from memos.project_memory._input_language import INPUT_PATTERNS
from memos.project_memory.add_evidence import unwitnessed_tokens


VERSION = re.compile(
    r"(?<![A-Za-z0-9_./-])[vV][0-9]+(?:[.][0-9]+)+(?![A-Za-z0-9_/-]|[.][A-Za-z0-9])"
)

# Keep punctuation inside a quantity. In particular, the individual digits of
# a version, date, range or exponent cannot witness an unrelated count.
_LITERAL = re.compile(INPUT_PATTERNS["timeline_literal"])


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
