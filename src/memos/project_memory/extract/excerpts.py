"""Choose a single omission in a member request so its quote can be resolved again."""

from __future__ import annotations

import json
import re

from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from collections.abc import Iterator


_FENCE = re.compile(r"^[ \t]*(`{3,}|~{3,})")
_HEADING = re.compile(r"^[ \t]*#{1,6}[ \t]+")
_MARKDOWN = re.compile(r"^[ \t]*(?:[|>]|(?:[-+*]|\d+[.)])[ \t]+)")
_BOUNDARIES = (
    re.compile(r"\r?\n(?:[ \t]*[-_*]{3,})?\r?\n"),
    re.compile(r"\n"),
    re.compile(r"[。！？；!?;]|\.(?=\s)"),
    re.compile(r"[,，、]|[ \t]+"),
)


def _blocks(text: str) -> Iterator[tuple[int, int, int]]:
    """Yield non-overlapping code interiors (priority 2) and Markdown blocks (1).
    Keep the language, closing fence and section heading outside the cut.
    """
    fence = ""
    markdown = False
    section = False
    start = offset = 0
    for line in text.splitlines(keepends=True):
        pos = offset
        offset += len(line)
        if fence:
            closing = line.strip()
            if len(closing) >= len(fence) and not closing.strip(fence[0]):
                yield 2, start, pos
                fence = ""
            continue

        opening = _FENCE.match(line)
        heading = _HEADING.match(line)
        item = _MARKDOWN.match(line)
        if markdown and (opening or heading or not line.strip() or not (section or item)):
            yield 1, start, pos
            markdown = section = False
        if opening:
            fence, start = opening[1], offset
        elif heading:
            markdown = section = True
            start = offset
        elif item and not markdown:
            markdown, start = True, pos
    if markdown:
        yield 1, start, offset


def member_block(text: str, needed: int, minimum: int) -> tuple[int, int]:
    """Prefer the largest fenced block, then Markdown, if one gap can cover the cut."""
    best = (0, 0)
    span = (0, len(text))
    for rank, start, end in _blocks(text):
        if rank < best[0]:
            continue
        end = start + len(text[start:end].rstrip("\r\n"))
        if end - start <= minimum:
            continue
        size = len(json.dumps(text[start:end], ensure_ascii=False)) - 2
        if size >= needed and (rank, size) > best:
            best = (rank, size)
            span = (start, end)
    return span


def at_boundaries(left: str, right: str, spare: int) -> tuple[str, str]:
    """Move the gap out to nearby delimiters without crossing the retention floor."""
    # Search only the inner quarter of each side. A distant blank line should
    # not erase most of a request when a sentence break is close to the cut.
    for boundary in _BOUNDARIES:
        left_end = max(
            (m.end() for m in boundary.finditer(left, len(left) * 3 // 4)),
            default=0,
        )
        match = boundary.search(right, 0, len(right) // 4)
        if left_end and len(left) - left_end <= spare:
            spare -= len(left) - left_end
            left = left[:left_end]
        if match and match.start() <= spare:
            right = right[match.start() :]
        if left_end or match:
            break
    return left, right
