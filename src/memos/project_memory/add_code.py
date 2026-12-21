"""Best-effort declaration boundaries for explicitly tagged, complete code fences."""

from __future__ import annotations

import re

from .add_chunks import _code_fence, _pack_code_lines


_HEADER = re.compile(
    r"(```|~~~)[ \t]*(js|javascript|ts|typescript|go|golang|c|sh|bash|shell)[ \t]*\r?", re.I
)
# A lone quote or /* indicates an unclosed literal/comment. Stop at that match.
_LITERAL = re.compile(
    r"""//[^\n]*|/\*.*?\*/|/\*|"(?:\\.|[^"\\\n])*"|'(?:\\.|[^'\\\n])*'|`[^`]*`|["'`/]""",
    re.S,
)
_CONTROL = frozenset(("if", "while", "for", "switch", "catch", "with", "return", "else"))


def _mask(source: str, language: str) -> str | None:
    """Hide braces inside comments and strings, preserving line numbers."""
    parts = []
    start = 0
    for match in _LITERAL.finditer(source):
        token = match[0]
        if token in {'"', "'", "`", "/*"}:
            return None
        if language in {"js", "javascript", "ts", "typescript"}:
            # Only treat a slash as division after a clear operand.
            if token == "/":
                prefix = source[start : match.start()].rstrip()
                if not prefix or not (prefix[-1].isalnum() or prefix[-1] in "_$)]"):
                    return None
                if prefix.split()[-1] in {"return", "case", "throw", "yield", "await"}:
                    return None
            if token.startswith("`") and ("${" in token or token.endswith("\\`")):
                return None
        parts.append(source[start : match.start()])
        parts.append(" " + "\n" * token.count("\n"))
        start = match.end()
    parts.append(source[start:])
    return "".join(parts)


def _declaration(header: str, language: str) -> bool:
    if not header:
        return False
    if language in {"go", "golang"}:
        return bool(re.match(r"func\b", header)) and "(" in header
    name, paren, _ = header.partition("(")
    if language == "c":
        return bool(
            paren and re.fullmatch(r"[\w\s*]+", name) and len(name.replace("*", " ").split()) >= 2
        )
    if re.match(r"(?:(?:export|default|abstract)\s+)*class\b", header):
        return True
    if header.endswith("=>"):
        return True
    # A named function or method, possibly with modifiers and a return type.
    return bool(paren and name.strip() and name.split()[0] not in _CONTROL and "." not in name)


def _brace_spans(source: str, language: str) -> list[tuple[int, int]]:
    if language == "c" and re.search(r"\\\r?\n", source):
        return []
    masked = _mask(source, language)
    if masked is None:
        return []
    spans = []
    stack = []
    header = []
    first = depth = 0
    for line, raw in enumerate(masked.split("\n"), 1):
        stripped = raw.strip()
        if not stripped:
            continue
        # Keep signatures across parameter lines and a brace on its own line.
        if not depth and not stripped.startswith("{"):
            header.clear()
        for token in re.findall(r"[{}();]|[^{}();]+", stripped):
            if not header:
                first = line
            if token == "{":
                stack.append(first if _declaration("".join(header).strip(), language) else None)
                header.clear()
            elif token == "}":
                if not stack:
                    return []
                begin = stack.pop()
                if begin:
                    spans.append((begin, line + 1))
                header.clear()
            elif token == ";":
                header.clear()
            else:
                depth += (token == "(") - (token == ")")
                if depth < 0:
                    return []
                header.append(token)
    return [] if stack or depth else spans


_SHELL_LITERAL = re.compile(r"""(?<!\S)#.*|'[^']*'|"(?:\\.|[^"\\])*"|\\.|["'\\`]|<<""")
_SHELL_FUNCTION = re.compile(r"(?:function\s+[\w-]+(?:\s*\(\s*\))?|[\w-]+\s*\(\s*\))\s*(\{)?")


def _shell_spans(source: str) -> list[tuple[int, int]]:
    """Recognize shell function headers and commands continued by unquoted backslashes."""
    spans = []
    functions = []
    pending = continuation = 0
    for line, raw in enumerate(source.split("\n")[:-1], 1):
        raw = raw.removesuffix("\r")
        continued = False
        parts = []
        start = 0
        for match in _SHELL_LITERAL.finditer(raw):
            token = match[0]
            if token in {"<<", "'", '"', "`"}:
                # Here-documents, unmatched quotes and backticks can span lines.
                return []
            parts.append(raw[start : match.start()])
            if token == "\\":
                continued = True
            elif not token.startswith("#"):
                parts.append("x")
            start = match.end()
        if continued:
            continuation = continuation or line
            continue
        if continuation:
            spans.append((continuation, line + 1))
            continuation = 0
            continue
        parts.append(raw[start:])
        code = "".join(parts).strip()
        if not code:
            continue
        if pending:
            if code != "{":
                return []
            functions.append(pending)
            pending = 0
        elif match := _SHELL_FUNCTION.fullmatch(code):
            if match[1]:
                functions.append(line)
            else:
                pending = line
        elif code in {"}", "};"}:
            if not functions:
                return []
            spans.append((functions.pop(), line + 1))
    return [] if functions or pending or continuation else spans


def declaration_windows(text: str, start: int, end: int, budget: int) -> list[tuple[int, int, int]]:
    """Return no windows when the caller should use its existing line fallback."""
    fence = _code_fence(text, start, end, _HEADER)
    if not fence:
        return []
    language, source, lines = fence
    spans = (
        _shell_spans(source)
        if language in {"bash", "sh", "shell"}
        else _brace_spans(source, language)
    )
    if not spans:
        return []
    return _pack_code_lines(text, lines, spans, budget)
