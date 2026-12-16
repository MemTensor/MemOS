"""cAST-style grouping for complete Python fences without a parser dependency."""

from __future__ import annotations

import ast
import os
import re

from itertools import pairwise

from .add_chunks import _greedy, _non_space


_PYTHON = re.compile(r"(```|~~~)[ \t]*(?:py|python3?)[ \t]*\r?", re.I)


def python_windows(text: str, start: int, end: int, budget: int) -> list[tuple[int, int, int]]:
    """Keep the outermost statements that fit, packing siblings in original order.

    Descendants of an oversized statement remain eligible. Work in source lines so
    UTF-8 byte columns cannot move a boundary into a multibyte character. A statement
    sharing a line with another statement is indivisible at that line.
    """
    if os.getenv("PROJECT_MEMORY_PYTHON_CAST") == "0" or end - start > 512_000:
        return []
    header = text.find("\n", start, end)
    footer = text.rfind("\n", start, end)
    if header < 0 or footer <= header:
        return []
    marker = _PYTHON.fullmatch(text, start, header)
    if not marker or text[footer + 1 : end].strip() != marker[1]:
        return []
    source = text[header + 1 : footer + 1]
    if "\r" in source.replace("\r\n", ""):
        return []
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return []

    lines = [start, header + 1]
    lines.extend(header + 1 + m.end() for m in re.finditer("\n", source))
    lines.append(end)
    sizes = [0]
    for a, b in pairwise(lines):
        sizes.append(sizes[-1] + _non_space(text[a:b]))
    # Line 0 is the opening fence. Map each start to the largest fitting
    # statement at that line, including any decorators and internal comments.
    stops = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.stmt) or node.end_lineno is None:
            continue
        a = node.lineno
        if (
            isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef)
            and node.decorator_list
        ):
            a = node.decorator_list[0].lineno
            # A parenthesized decorator can have its first expression on a later line.
            while a > 1 and not text[lines[a] : lines[a + 1]].lstrip().startswith("@"):
                a -= 1
        b = node.end_lineno + 1
        if sizes[b] - sizes[a] <= budget:
            stops[a] = max(b, stops.get(a, 0))
    units = []
    i = 0
    while i < len(lines) - 1:
        j = stops.get(i, i + 1)
        units.append((lines[i], lines[j], sizes[j] - sizes[i]))
        i = j
    return _greedy(units, budget)
