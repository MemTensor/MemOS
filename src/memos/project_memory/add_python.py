"""cAST-style grouping for complete Python fences without a parser dependency."""

from __future__ import annotations

import ast
import os
import re

from .add_chunks import _code_fence, _pack_code_lines


_PYTHON = re.compile(r"(```|~~~)[ \t]*(py|python3?)[ \t]*\r?", re.I)


def python_windows(text: str, start: int, end: int, budget: int) -> list[tuple[int, int, int]]:
    """Keep the outermost statements that fit, packing siblings in original order.

    Descendants of an oversized statement remain eligible. Work in source lines so
    UTF-8 byte columns cannot move a boundary into a multibyte character. A statement
    sharing a line with another statement is indivisible at that line.
    """
    if os.getenv("PROJECT_MEMORY_PYTHON_CAST") == "0":
        return []
    fence = _code_fence(text, start, end, _PYTHON)
    if not fence:
        return []
    _, source, lines = fence
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError, OverflowError, RecursionError):
        return []

    spans = []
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
        spans.append((a, node.end_lineno + 1))
    return _pack_code_lines(text, lines, spans, budget)
