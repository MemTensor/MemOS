"""Source chunks of accepted messages (Add 04): one request's text, tool results, code and
attachment text, cut by scenario into `message_chunks` rows.

- dialog: user and assistant prose. Adjacent short messages of the request merge up to
  `dialog_tokens`; prose above `split_tokens` is split at paragraphs into `dialog_tokens`
  windows that overlap by about `overlap_percent`.
- tool: a tool result, with its call (name, path, command) as a one-line prefix; the call is
  never a chunk of its own. A long result is split at line breaks into `tool_tokens` windows
  and only the first, the last and those matching an error pattern are embedded (the others
  are `skipped`: full text only). An output identical to an earlier one is chunked once.
- code: a diff is split per `diff --git` file and then per `@@` section, other code per fenced
  block; adjacent small pieces merge up to `code_chars` non-whitespace characters (never down
  to single functions).
- attachment: parsed Markdown split by heading hierarchy, sections merged to
  `section_min_tokens`..`section_max_tokens`, code blocks and tables kept whole; one chunk
  per image description.

A chunk never crosses one Add request (a Turn) or a conversation: callers pass one request's
messages. Its content is the newline-joined source slices of its `source_refs` (code-point
half-open ranges of `/content` or `/attachments/<i>/text`); its prefix is the template
`chat_time | role | tool or path | heading path`, embedded and indexed with the content.
Sizes come from `project_memory_limits` (`ChunkSettings.from_limits`).
"""

from __future__ import annotations

import json
import re

from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse
from uuid import uuid4

from memos.configs.project_memory_limits import LIMITS
from memos.log import get_logger
from memos.project_dbs.item import MessageChunk, SourceRef


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Sequence

    from memos.configs.project_memory_limits import LengthSettings
    from memos.project_dbs.base import BaseProjectDB

    from .add_store import PostgresAddStore

    Count = Callable[[str], int]

_Unit = tuple[int, int, int]  # (start, end, size): a span and its tokens or characters

logger = get_logger(__name__)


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
_ARGUMENT_CHARS = 160


def _count_tokens(text: str) -> int:
    from memos.mem_reader.utils import count_tokens_text

    return count_tokens_text(text)


@dataclass(frozen=True)
class ChunkSettings:
    """Chunk sizes; see project_memory_limits.yaml (chunk_*)."""

    dialog_tokens: int = 1024
    split_tokens: int = 2048
    overlap_percent: int = 12
    tool_tokens: int = 2048
    code_chars: int = 2000
    section_min_tokens: int = 512
    section_max_tokens: int = 1024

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


@dataclass
class _Builder:
    project_id: str
    conversation_key: str
    count: Count
    chunks: list[MessageChunk] = field(default_factory=list)

    def add(self, pieces: Sequence[_Piece]) -> None:
        refs: list[SourceRef] = []
        for piece in pieces:
            last = refs[-1] if refs else None
            if last and (last.message_id, last.source_path) == (
                piece.message["message_id"],
                piece.path,
            ):
                last.end = piece.end  # pieces of one field merge into one slice
            else:
                refs.append(
                    SourceRef(
                        message_id=piece.message["message_id"],
                        source_path=piece.path,
                        start=piece.start,
                        end=piece.end,
                    )
                )
        messages = {piece.message["message_id"]: piece.message for piece in pieces}
        content = "\n".join(_field(messages[r.message_id], r.source_path)[r.start : r.end]
                            for r in refs)  # fmt: skip
        first = pieces[0]
        roles = list(dict.fromkeys(piece.message["role"] for piece in pieces))
        parts = [_time(first.message["chat_time"]), ", ".join(roles), *first.parts]
        files = list(dict.fromkeys(name for piece in pieces for name in piece.files))
        if files:
            parts.append("path=" + ",".join(files))
        seqs = [int(message["message_seq"]) for message in messages.values()]
        self.chunks.append(
            MessageChunk(
                id=f"chunk_{uuid4().hex}",
                project_id=self.project_id,
                conversation_key=self.conversation_key,
                chunk_kind=first.kind,
                prefix=" | ".join(part for part in parts if part),
                message_seq_start=min(seqs),
                message_seq_end=max(seqs),
                source_refs=refs,
                content=content,
                token_count=self.count(content),
                embed_status="pending" if any(p.status == "pending" for p in pieces) else "skipped",
            )
        )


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


def _code_chunks(
    builder: _Builder,
    message: dict[str, Any],
    settings: ChunkSettings,
    parts: tuple[str, ...] = (),
) -> None:
    text = message["content"]
    budget = settings.code_chars
    pieces = []
    for s, e, files in _code_pieces(text, 0, len(text)):
        size = _non_space(text[s:e])
        windows = [(s, e, size)]
        if size > budget:
            lines = [(ls, le, _non_space(text[ls:le])) for ls, le in _spans(text, s, e, _NEWLINE)]
            windows = _greedy(lines, budget)
        for ws, we, n in windows:
            pieces.append(_Piece(message, "/content", ws, we, n, "code", parts, files=files))
    for group in _merge(pieces, budget):
        builder.add(group)


def _tool_chunks(
    builder: _Builder,
    message: dict[str, Any],
    settings: ChunkSettings,
    count: Count,
    call: dict[str, Any],
) -> None:
    text = message["content"]
    parts = _tool_parts(call)
    if _DIFF_FILE.search(text):
        _code_chunks(builder, message, settings, parts)
        return
    start, end = _trim(text, 0, len(text))
    if count(text[start:end]) <= settings.tool_tokens:
        windows = [(start, end, 0)]
    else:
        lines = _units(text, _spans(text, start, end, _NEWLINE), settings.tool_tokens, count)
        windows = _greedy(lines, settings.tool_tokens)
    last = len(windows) - 1
    for index, (s, e, _) in enumerate(windows):
        embedded = index in (0, last) or _ERROR.search(text, s, e) is not None
        builder.add([_Piece(message, "/content", s, e, 0, "tool", parts,
                            "pending" if embedded else "skipped")])  # fmt: skip


def _dialog_pieces(message: dict[str, Any], settings: ChunkSettings, count: Count) -> list[_Piece]:
    text = message["content"]
    start, end = _trim(text, 0, len(text))
    size = count(text[start:end])
    if size <= settings.split_tokens:
        return [_Piece(message, "/content", start, end, size, "dialog")]
    return [
        _Piece(message, "/content", s, e, settings.dialog_tokens + 1, "dialog")  # never merged
        for s, e in _prose_windows(text, start, end, settings, count)
    ]


def chunk_messages(
    project_id: str,
    conversation_key: str,
    messages: Sequence[dict[str, Any]],
    settings: ChunkSettings | None = None,
    *,
    count: Count | None = None,
) -> list[MessageChunk]:
    """Chunks of one request's messages (message_seq order): their text, tool results and
    code, then the text of their attachments already parsed. System messages are skipped."""
    settings = settings or ChunkSettings.from_limits()
    count = count or _count_tokens
    builder = _Builder(project_id, conversation_key, count)
    dialog: list[_Piece] = []
    seen_outputs: set[str] = set()
    invocations: dict[str, dict[str, Any]] = {}

    def flush() -> None:
        for group in _merge(dialog, settings.dialog_tokens):
            builder.add(group)
        dialog.clear()

    for message in messages:
        if message["role"] == "system":
            continue
        calls = {
            call["id"]: call
            for call in message.get("tool_calls") or []
            if isinstance(call, dict) and isinstance(call.get("id"), str)
        }
        if message["role"] == "assistant":
            invocations.update(calls)
        text = message.get("content") or ""
        if not text.strip():
            flush()  # a call without output still separates the dialog around it
            continue
        if message["role"] == "tool":
            flush()
            if text.strip() in seen_outputs:
                continue
            seen_outputs.add(text.strip())
            call_id = message.get("tool_call_id")
            call = calls.get(call_id) or invocations.get(call_id) or {}
            _tool_chunks(builder, message, settings, count, call)
        elif _has_code(text):
            flush()
            _code_chunks(builder, message, settings)
        else:
            dialog.extend(_dialog_pieces(message, settings, count))
    flush()
    for message in messages:
        if message["role"] != "system":
            builder.chunks.extend(
                chunk_attachments(project_id, conversation_key, message, settings, count=count)
            )
    return builder.chunks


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


def chunk_attachments(
    project_id: str,
    conversation_key: str,
    message: dict[str, Any],
    settings: ChunkSettings | None = None,
    *,
    count: Count | None = None,
    positions: Iterable[int] | None = None,
) -> list[MessageChunk]:
    """Chunks of a message's parsed attachment text (status done); `positions` limits them
    to those attachments (indexes into messages.attachments)."""
    settings = settings or ChunkSettings.from_limits()
    count = count or _count_tokens
    builder = _Builder(project_id, conversation_key, count)
    wanted = None if positions is None else set(positions)
    for index, item in enumerate(message.get("attachments") or []):
        text = item.get("text") or ""
        if item.get("status") != "done" or not text.strip():
            continue
        if wanted is not None and index not in wanted:
            continue
        path = f"/attachments/{index}/text"
        name = (_attachment_name(item),)
        if item.get("type") == "image":
            s, e = _trim(text, 0, len(text))
            builder.add([_Piece(message, path, s, e, 0, "attachment", name)])
            continue
        pieces = []
        budget = settings.section_max_tokens
        for s, e, level, heading in _sections(text):
            parts = (*name, " > ".join(heading)) if heading else name
            size = count(text[s:e])
            if size <= budget:
                pieces.append(_Piece(message, path, s, e, size, "attachment", parts, level=level))
                continue
            units: list[_Unit] = []
            for bs, be, atomic in _blocks(text, s, e):
                if atomic:  # code blocks and tables stay whole
                    units.append((bs, be, count(text[bs:be])))
                else:
                    units.extend(_units(text, [(bs, be)], budget, count))
            for n, (ws, we, tokens) in enumerate(_greedy(units, budget)):
                pieces.append(_Piece(message, path, ws, we, tokens, "attachment", parts,
                                     level=level if n == 0 else 0))  # fmt: skip
        for group in _merge(pieces, budget, at_level=settings.section_min_tokens):
            builder.add(group)
    return builder.chunks


# ---------- writing: the fast path, attachment text and the vector backfill ----------
EMBED_CHARS = 8000  # prefix and content sent to the embedder; the stored chunk stays whole


def _embed_text(chunk: MessageChunk) -> str:
    return f"{chunk.prefix}\n{chunk.content}"[:EMBED_CHARS] if chunk.prefix else chunk.content


class SourceChunks:
    """Writes message_chunks rows and their vectors.

    - `write_request`: the fast path after the acceptance transaction commits; the request's
      new messages are chunked, embedded in one batch (one call per chunk when the batch
      fails, the pattern of `MultiModalStructMemReader._embed_memory_items`) and inserted. A
      chunk whose vector failed stays pending for the backfill; nothing here fails the Add.
    - `write_attachments`: the text of attachments parsed after acceptance, once per
      attachment.
    - `backfill`: the queue timer embeds pending chunks and retries failed ones (three
      attempts in all).
    """

    def __init__(
        self,
        store: PostgresAddStore,
        db: BaseProjectDB,
        embedder: Callable[[list[str]], list[list[float]]] | None,
        settings: ChunkSettings | None = None,
    ) -> None:
        self.store = store
        self.db = db
        self.embedder = embedder
        self.settings = settings or ChunkSettings.from_limits()

    def write_request(
        self, project_id: str, conversation_key: str, messages: Sequence[dict[str, Any]]
    ) -> list[MessageChunk]:
        chunks = chunk_messages(project_id, conversation_key, messages, self.settings)
        if not chunks:
            return []
        wanted = [chunk for chunk in chunks if chunk.embed_status == "pending"]
        if self.embedder is not None and wanted:
            for chunk, vector in zip(wanted, self._vectors(wanted).values(), strict=True):
                chunk.embed_attempt = 1
                if vector is not None:
                    chunk.embedding, chunk.embed_status = vector, "done"
        return self.db.insert_chunks(None, chunks)

    def write_attachments(
        self, project_id: str, conversation_key: str, message_id: str
    ) -> list[MessageChunk]:
        """Chunk the parsed attachments of a message that have no chunks yet."""
        with self.store.transaction() as cursor:
            lock = json.dumps([self.store.schema_name, "attachment-chunks", project_id,
                               conversation_key, message_id])  # fmt: skip
            cursor.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (lock,))
            cursor.execute(
                """SELECT message_id, message_seq, role, content, chat_time, attachments
                   FROM messages
                   WHERE project_id = %s AND conversation_key = %s AND message_id = %s""",
                (project_id, conversation_key, message_id),
            )
            message = cursor.fetchone()
            if message is None or message["role"] == "system":
                return []
            cursor.execute(
                """SELECT DISTINCT ref->>'source_path' AS path
                   FROM message_chunks k, jsonb_array_elements(k.source_refs) ref
                   WHERE k.project_id = %s AND k.conversation_key = %s
                     AND ref->>'message_id' = %s
                     AND ref->>'source_path' LIKE '/attachments/%%'""",
                (project_id, conversation_key, message_id),
            )
            chunked = {int(row["path"].split("/")[2]) for row in cursor.fetchall()}
            positions = [
                index
                for index, item in enumerate(message["attachments"] or [])
                if item.get("status") == "done" and index not in chunked
            ]
            if not positions:
                return []
            chunks = chunk_attachments(
                project_id, conversation_key, message, self.settings, positions=positions
            )
            inserted = self.db.insert_chunks(cursor, chunks)
        if self.embedder is not None and inserted:
            self.db.set_chunk_embeddings(None, self._vectors(inserted))
        return inserted

    def backfill(self, limit: int = 100) -> int:
        """Embed chunks still waiting for a vector; returns how many got one."""
        if self.embedder is None:
            return 0
        chunks = self.db.list_pending_chunks(limit)
        if not chunks:
            return 0
        results = self._vectors(chunks)
        self.db.set_chunk_embeddings(None, results)
        return sum(vector is not None for vector in results.values())

    def _vectors(self, chunks: Sequence[MessageChunk]) -> dict[str, list[float] | None]:
        """One batch, else one call per chunk; None where the vector failed."""
        from .add_index import _vectors
        from .add_layout import vector_values

        dim = self.store.dim
        texts = [_embed_text(chunk) for chunk in chunks]
        try:
            vectors = _vectors(self.embedder, texts, dim)
            return {c.id: vector_values(v) for c, v in zip(chunks, vectors, strict=True)}
        except Exception as exc:
            logger.warning("[EMBED_FALLBACK] chunk batch of %d failed (%s)", len(texts),
                           type(exc).__name__)  # fmt: skip
        out: dict[str, list[float] | None] = {}
        for chunk, text in zip(chunks, texts, strict=True):
            try:
                out[chunk.id] = vector_values(_vectors(self.embedder, [text], dim)[0])
            except Exception as exc:
                logger.warning("Project chunk vector failed (%s)", type(exc).__name__)
                out[chunk.id] = None
        return out
