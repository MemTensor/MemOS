"""Chunk rules of the messages rows (Add 04): how one message field is cut into rows.

- dialog: user and assistant prose. Up to `split_tokens` it is one row; longer prose is split
  at paragraphs into `dialog_tokens` windows that overlap by about `overlap_percent`.
- tool: a tool result, with its call (name, path, command) as a one-line prefix. A long result
  is split at line breaks into `tool_tokens` windows and only the first, the last and those
  matching an error pattern are embedded (the others are `skipped`: full text only). The call's
  arguments are a row of their own, full text only.
- code: a diff is split per `diff --git` file and then per `@@` section, other code per fenced
  block. Large fences preserve fitting Python statements or recognized declarations.
  Adjacent small pieces merge up to `code_chars` non-whitespace characters.
- attachment: parsed Markdown split by heading hierarchy, sections merged to
  `section_min_tokens`..`section_max_tokens`, code blocks and tables kept whole; one row per
  image description.

A row never crosses a message: `add_rows.message_rows` applies these rules to one message and
builds the rows, each with a prefix of the template `chat_time | role | tool or path | heading
path` that is embedded and indexed with its content. Sizes come from `project_memory_limits`
(`ChunkSettings.from_limits`).

"""

from __future__ import annotations

import json
import re

from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import pairwise
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse

from memos.configs.project_memory_limits import LIMITS
from memos.project_memory import config


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable

    from memos.configs.project_memory_limits import LengthSettings

    Count = Callable[[str], int]

_Unit = tuple[int, int, int]  # (start, end, size): a span and its tokens or characters

_BLANK_LINE = re.compile(r"\n[ \t]*\n")
_DIFF_FILE = re.compile(r"^diff --git a/(\S+) b/(\S+)", re.M)
_HUNK = re.compile(r"^@@ ", re.M)
_FENCE = re.compile(r"^[ \t]*(```|~~~)")
_HEADING = re.compile(r"^(#{1,6})[ \t]+(.+?)[ \t#]*$")
_WORD_BREAK = frozenset("。！？；，、,.;!?")
_ERROR = re.compile(
    r"\b(error|errors|exception|traceback|failed|failure|fatal|panic|denied|refused|"
    r"timed out|timeout|segmentation fault)\b|exit (code|status) [1-9]|\bE\d{3,}\b",
    re.I,
)
_PATH_KEYS = ("path", "file_path", "filepath", "file", "filename", "target_file", "directory")
_COMMAND_KEYS = ("command", "cmd", "script")
_ARGUMENT_CHARS = config.ROW_ARGUMENT_CHARS


def _count_tokens(text: str) -> int:
    from memos.mem_reader.utils import count_tokens_text

    return count_tokens_text(text)


@dataclass(frozen=True)
class ChunkSettings:
    """Chunk sizes; see project_memory_limits.yaml (chunk_*)."""

    dialog_tokens: int = LIMITS.chunk_dialog_tokens
    split_tokens: int = LIMITS.chunk_split_tokens
    overlap_percent: int = LIMITS.chunk_overlap_percent
    tool_tokens: int = LIMITS.chunk_tool_tokens
    code_chars: int = LIMITS.chunk_code_chars
    section_min_tokens: int = LIMITS.chunk_section_min_tokens
    section_max_tokens: int = LIMITS.chunk_section_max_tokens

    @classmethod
    def from_limits(cls, limits: LengthSettings | None = None) -> ChunkSettings:
        limits = limits or LIMITS
        return cls(**{name: getattr(limits, f"chunk_{name}") for name in vars(cls())})


@dataclass
class _Piece:
    """A span of one source field, before pieces are merged into chunks."""

    message: dict[str, Any]
    path: str  # /content or /attachments/<i>/text
    start: int
    end: int
    size: int  # tokens, or non-whitespace characters for code
    kind: str
    parts: tuple[str, ...] = ()  # prefix parts after time and role
    status: str = "pending"
    files: tuple[str, ...] = ()  # diff files, for the path= prefix of merged code
    level: int = 0  # heading level that starts this piece (0: none)


def _time(value: Any) -> str:
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        return ""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc)
    return value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _field(message: dict[str, Any], path: str) -> str:
    if path == "/content":
        return message.get("content") or ""
    index = int(path.split("/")[2])
    return (message.get("attachments") or [])[index].get("text") or ""


def _trim(text: str, start: int, end: int) -> tuple[int, int]:
    while start < end and text[start].isspace():
        start += 1
    while end > start and text[end - 1].isspace():
        end -= 1
    return start, end


def _spans(text: str, start: int, end: int, separator: re.Pattern[str]) -> list[tuple[int, int]]:
    """Trimmed, non-empty spans of text[start:end] between separator matches."""
    out, position = [], start
    for match in separator.finditer(text, start, end):
        out.append(_trim(text, position, match.start()))
        position = match.end()
    out.append(_trim(text, position, end))
    return [(s, e) for s, e in out if s < e]


_NEWLINE = re.compile(r"\n")
_SPACE = re.compile(r"\s+")


def _word_units(text: str, start: int, end: int, budget: int, count: Count) -> list[_Unit]:
    """A line too long for one window, cut between words (between characters without any)."""
    units: list[_Unit] = []
    for s, e in _spans(text, start, end, _SPACE):
        size = count(text[s:e])
        if size <= budget:
            units.append((s, e, size))
            continue
        step = max(1, (e - s) * budget // max(size, 1))
        units.extend((i, min(i + step, e), count(text[i : i + step])) for i in range(s, e, step))
    return units


def _greedy(units: list[_Unit], budget: int) -> list[_Unit]:
    """Consecutive units joined while their sizes sum within budget (sizes add up: counting
    each joined span again would be quadratic on long logs)."""
    windows: list[_Unit] = []
    for s, e, size in units:
        if windows and windows[-1][2] + size <= budget:
            windows[-1] = (windows[-1][0], e, windows[-1][2] + size)
        else:
            windows.append((s, e, size))
    return windows


def _code_fence(
    text: str, start: int, end: int, pattern: re.Pattern[str]
) -> tuple[str, str, list[int]] | None:
    """Extract a complete tagged fence and map source lines to absolute offsets."""
    if end - start > 512_000:
        return None
    header = text.find("\n", start, end)
    footer = text.rfind("\n", start, end)
    if header < 0 or footer <= header:
        return None
    marker = pattern.fullmatch(text, start, header)
    if not marker or text[footer + 1 : end].strip() != marker[1]:
        return None
    source = text[header + 1 : footer + 1]
    if "\r" in source.replace("\r\n", ""):
        return None
    lines = [start, header + 1]
    lines.extend(header + 1 + m.end() for m in re.finditer("\n", source))
    lines.append(end)
    return marker[2].lower(), source, lines


def _pack_code_lines(
    text: str, lines: list[int], spans: Iterable[tuple[int, int]], budget: int
) -> list[_Unit]:
    """Pack outermost fitting line ranges, keeping oversized parents' children eligible.

    Ranges are half-open, starting at source line 1. Line 0 holds the opening fence.
    Prefix sums keep nested range checks constant-time.
    """
    sizes = [0]
    for a, b in pairwise(lines):
        sizes.append(sizes[-1] + _non_space(text[a:b]))
    stops = {}
    for a, b in spans:
        if sizes[b] - sizes[a] <= budget:
            stops[a] = max(b, stops.get(a, 0))
    units = []
    i = 0
    while i < len(lines) - 1:
        j = stops.get(i, i + 1)
        units.append((lines[i], lines[j], sizes[j] - sizes[i]))
        i = j
    return _greedy(units, budget)


def _units(text: str, spans: list[tuple[int, int]], budget: int, count: Count) -> list[_Unit]:
    """Spans within budget with their size; longer ones cut at line breaks, then between
    words."""
    out: list[_Unit] = []
    for s, e in spans:
        size = count(text[s:e])
        if size <= budget:
            out.append((s, e, size))
            continue
        for ls, le in _spans(text, s, e, _NEWLINE):
            line = count(text[ls:le])
            if line <= budget:
                out.append((ls, le, line))
            else:
                out.extend(_greedy(_word_units(text, ls, le, budget, count), budget))
    return out


def _overlap_start(text: str, start: int, end: int, need: float, count: Count) -> int:
    """The latest word start in text[start:end] whose suffix holds at least `need` tokens;
    `end` (no overlap) when the window is shorter."""
    for position in range(end - 1, start, -1):
        word_start = not text[position].isspace() and (
            text[position - 1].isspace() or text[position - 1] in _WORD_BREAK
        )
        if word_start and count(text[position:end]) >= need:
            return position
    return end


def _prose_windows(
    text: str, start: int, end: int, settings: ChunkSettings, count: Count
) -> list[tuple[int, int]]:
    """Paragraph-bounded windows of dialog_tokens that overlap by about overlap_percent."""
    budget = settings.dialog_tokens
    need = budget * settings.overlap_percent / 100
    units = _units(text, _spans(text, start, end, _BLANK_LINE), budget, count)
    windows: list[tuple[int, int]] = []
    position, carried, index = units[0][0], 0, 0  # carried: the overlap's tokens
    while index < len(units):
        size, last = carried + units[index][2], index
        while last + 1 < len(units) and size + units[last + 1][2] <= budget:
            last += 1
            size += units[last][2]
        windows.append((position, units[last][1]))
        index = last + 1
        if index >= len(units):
            break
        position = _overlap_start(text, position, units[last][1], need, count)
        carried = count(text[position : units[last][1]]) if position < units[last][1] else 0
        if not carried or carried + units[index][2] > budget:
            position, carried = units[index][0], 0
    return windows


def _code_pieces(text: str, start: int, end: int) -> list[tuple[int, int, tuple[str, ...]]]:
    """A diff per file and hunk, else prose and fenced blocks; (start, end, diff files)."""
    if _DIFF_FILE.search(text, start, end):
        cuts = sorted(
            {start}
            | {m.start() for m in _DIFF_FILE.finditer(text, start, end)}
            | {m.start() for m in _HUNK.finditer(text, start, end)}
        )
        pieces, current = [], ()
        for s, e in zip(cuts, [*cuts[1:], end], strict=True):
            header = _DIFF_FILE.match(text, s)
            if header:
                current = (header[2],)
            s, e = _trim(text, s, e)
            if s < e:
                pieces.append((s, e, current))
        return pieces
    pieces, block_start, position, fenced = [], start, start, False
    for line_start, line_end in _lines(text, start, end):
        if not _FENCE.match(text[line_start:line_end]):
            continue
        if not fenced:
            pieces.append((*_trim(text, position, line_start), ()))
            block_start, fenced = line_start, True
        else:
            pieces.append((*_trim(text, block_start, line_end), ()))
            position, fenced = line_end, False
    pieces.append((*_trim(text, block_start if fenced else position, end), ()))
    return [(s, e, files) for s, e, files in pieces if s < e]


def _lines(text: str, start: int, end: int) -> Iterable[tuple[int, int]]:
    position = start
    while position < end:
        stop = text.find("\n", position, end)
        stop = end if stop < 0 else stop
        yield position, stop
        position = stop + 1


def _has_code(text: str) -> bool:
    return bool(_DIFF_FILE.search(text)) or any(_FENCE.match(line) for line in text.split("\n"))


def _non_space(text: str) -> int:
    return len(text) - sum(1 for c in text if c.isspace())


def _merge(pieces: list[_Piece], budget: int, *, at_level: int | None = None) -> list[list[_Piece]]:
    """Adjacent pieces merged while their sizes sum within budget; with `at_level`, a group
    of at least that size also ends where a heading no deeper than its first one starts."""
    groups: list[list[_Piece]] = []
    size = 0
    for piece in pieces:
        if groups:
            first = groups[-1][0].level or 7
            section_end = (
                at_level is not None and size >= at_level and 0 < piece.level <= first
            )  # fmt: skip
            if size + piece.size <= budget and not section_end:
                groups[-1].append(piece)
                size += piece.size
                continue
        groups.append([piece])
        size = piece.size
    return groups


def _tool_parts(call: dict[str, Any]) -> tuple[str, ...]:
    """The call as one line: tool=<name> path=<...> cmd=<...>."""
    function = call.get("function") or {}
    name = function.get("name")
    if not name:
        return ()
    try:
        arguments = json.loads(function.get("arguments") or "{}")
    except (TypeError, ValueError):
        arguments = {}
    line = [f"tool={name}"]
    if isinstance(arguments, dict):
        for label, keys in (("path", _PATH_KEYS), ("cmd", _COMMAND_KEYS)):
            value = next((arguments[k] for k in keys if arguments.get(k)), None)
            if isinstance(value, list):
                value = " ".join(str(item) for item in value)
            if value is not None:
                value = " ".join(str(value).split())[:_ARGUMENT_CHARS]
                line.append(f"{label}={value}")
    return (" ".join(line),)


def _sections(text: str) -> list[tuple[int, int, int, tuple[str, ...]]]:
    """Markdown sections (start, end, heading level, heading path); headings inside fenced
    code do not count."""
    heads: list[tuple[int, int, str]] = []
    fenced = False
    for line_start, line_end in _lines(text, 0, len(text)):
        line = text[line_start:line_end]
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and (match := _HEADING.match(line)):
            heads.append((line_start, len(match[1]), match[2].strip()))
    sections: list[tuple[int, int, int, tuple[str, ...]]] = []
    levels: list[int] = []  # heading levels of the current path
    path: list[str] = []
    bounds = [(0, 0, ""), *heads]
    for index, (start, level, title) in enumerate(bounds):
        if level:
            while levels and levels[-1] >= level:
                levels.pop()
                path.pop()
            levels.append(level)
            path.append(title)
        end = bounds[index + 1][0] if index + 1 < len(bounds) else len(text)
        s, e = _trim(text, start, end)
        if s < e:
            sections.append((s, e, level, tuple(path)))
    return sections


def _blocks(text: str, start: int, end: int) -> list[tuple[int, int, bool]]:
    """Blank-line separated blocks of a section; fenced code and tables are atomic."""
    blocks, block_start, fenced = [], None, False
    for line_start, line_end in _lines(text, start, end):
        line = text[line_start:line_end]
        if _FENCE.match(line):
            fenced = not fenced
        if not line.strip() and not fenced:
            if block_start is not None:
                blocks.append((block_start, line_start))
                block_start = None
        elif block_start is None:
            block_start = line_start
    if block_start is not None:
        blocks.append((block_start, end))
    out = []
    for s, e in blocks:
        s, e = _trim(text, s, e)
        if s < e:
            body = text[s:e]
            atomic = "```" in body or "~~~" in body or body.lstrip().startswith("|")
            out.append((s, e, atomic))
    return out


def _attachment_name(item: dict[str, Any]) -> str:
    if item.get("filename"):
        return str(item["filename"])
    url = item.get("url") or ""
    if url.startswith(("http://", "https://")):
        return urlparse(url).path.rsplit("/", 1)[-1] or item.get("type", "")
    return item.get("type") or ""


# Prefix and content sent to the embedder. The stored row stays whole.
EMBED_CHARS = config.ROW_EMBED_CHARS
