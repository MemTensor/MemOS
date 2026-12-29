"""Rows of the messages table: one fragment of one field of one message (Add 04).

Acceptance, the attachment parser and the in-place upgrade turn messages into rows with the
chunk rules of add_chunks; a row never spans two messages:

- /content of a user or assistant message: one dialog row, or overlapping paragraph windows
  when the text is long; code rows (per file, diff section or fenced block) when it holds code;
- /content of a tool message: tool windows split at line breaks, of which only the first, the
  last and those mentioning an error are embedded (the others `skipped`: full text only); code
  rows for a diff. The prefix names the call (tool, path, command);
- /tool_calls/<i>/function/arguments: one row per call holding the arguments whole, full text
  only (`skipped`);
- /attachments/<i>/text: one placeholder row per attachment (content '', the attachment JSON
  pending; `skipped` until it has text), replaced by the parsed text's sections later
  (`attachment_text_rows`); text known on arrival (a file the gateway parsed) is cut at once.

The rows of a field cover all of it ([0, len) in code points; the blank text between two
windows goes to the earlier row), so joining them without their overlaps gives the field back
(`memos.project_dbs.message_rows`). Only system messages take no turn. A message
with no other fields retains a blank content row so its task can be tracked.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from memos.project_dbs.item import Message, MessageAttachment
from memos.project_memory import config

from .add_chunks import (
    _DIFF_FILE,
    _ERROR,
    _NEWLINE,
    EMBED_CHARS,
    ChunkSettings,
    _attachment_name,
    _blocks,
    _code_pieces,
    _count_tokens,
    _greedy,
    _has_code,
    _merge,
    _non_space,
    _overlap_start,
    _Piece,
    _prose_windows,
    _sections,
    _spans,
    _time,
    _tool_parts,
    _trim,
    _units,
)
from .add_code import declaration_windows
from .add_python import python_windows


if TYPE_CHECKING:
    from collections.abc import Callable, Mapping, Sequence

    Count = Callable[[str], int]

# (start, end, chunk_kind, prefix parts, embed_status) of one row in its field
_Window = tuple[int, int, str, tuple[str, ...], str]

# Fields every row of a message repeats.
MESSAGE_FIELDS = ("project_id", "conversation_key", "message_id", "message_seq", "turn_seq",
                  "role", "agent_id", "chat_time", "accept_time", "task_id")  # fmt: skip


def new_row_id() -> str:
    return f"row_{uuid4().hex}"


def produces_rows(message: Mapping[str, Any]) -> bool:
    """Every valid non-system message has a row, including a silent tool reply."""
    return message.get("role") != "system" and bool(
        message.get("role") == "tool"
        or message.get("content")
        or message.get("tool_calls")
        or message.get("attachments")
    )


def _cover(windows: list[_Window], length: int) -> list[_Window]:
    """Stretch the windows of one field so that together they cover [0, length)."""
    windows = sorted(windows, key=lambda window: window[0])
    out = []
    for index, (start, end, *rest) in enumerate(windows):
        following = windows[index + 1][0] if index + 1 < len(windows) else length
        out.append((0 if index == 0 else start, max(end, following), *rest))
    return out


def _code_windows(text: str, settings: ChunkSettings, parts: tuple[str, ...]) -> list[_Window]:
    """A diff per file and section, other code per fenced block; small neighbours merged up
    to code_chars non-whitespace characters."""
    budget = settings.code_chars
    diff = _DIFF_FILE.search(text)
    pieces = []
    for s, e, files in _code_pieces(text, 0, len(text)):
        size = _non_space(text[s:e])
        windows = [(s, e, size)]
        if size > budget:
            windows = []
            if not diff:
                windows = python_windows(text, s, e, budget) or declaration_windows(
                    text, s, e, budget
                )
        if not windows:
            lines = [(ls, le, _non_space(text[ls:le])) for ls, le in _spans(text, s, e, _NEWLINE)]
            windows = _greedy(lines, budget)
        for ws, we, n in windows:
            pieces.append(_Piece({}, "", ws, we, n, "code", parts, files=files))
    out: list[_Window] = []
    for group in _merge(pieces, budget):
        files = list(dict.fromkeys(name for piece in group for name in piece.files))
        path = ("path=" + ",".join(files),) if files else ()
        out.append((group[0].start, group[-1].end, "code", (*parts, *path), "pending"))
    return out


def _fit_end(text: str, start: int, stop: int, budget: int, count: Count) -> int:
    """Fit a raw slice, including separators. Bound every probe by the vector input size."""
    if count(text[start:stop]) > budget:
        low, high = start, stop
        while high - low > 1:
            mid = (low + high) // 2
            if count(text[start:mid]) <= budget:
                low = mid
            else:
                high = mid
        # A single code point is indivisible even with a custom one-token limit.
        stop = max(start + 1, low)
    return stop


def _tool_end(text: str, start: int, stop: int, budget: int, count: Count) -> int:
    stop = _fit_end(text, start, stop, budget, count)
    if stop == len(text):
        return stop
    # Tokenizers can merge across a separator. Recheck after backing up.
    line = text.rfind("\n", start, stop) + 1
    if line > start and count(text[start:line]) <= budget:
        return line
    return stop


def _tool_windows(
    text: str, settings: ChunkSettings, count: Count, parts: tuple[str, ...], prefix: str
) -> list[_Window]:
    if _DIFF_FILE.search(text):
        return _code_windows(text, settings, parts)
    if not text.strip():
        return []
    width = EMBED_CHARS - len(prefix) - 1
    errors = iter(_ERROR.finditer(text))
    error = next(errors, None)
    windows = []
    start = 0
    while start < len(text):
        end = _tool_end(text, start, min(start + width, len(text)), settings.tool_tokens, count)
        embed = start == 0 or end == len(text)
        while error and error.start() < end:
            # Keep a marker and the start of its diagnostic together on very long lines.
            if (
                start < error.start()
                and end < len(text)
                and error.end() + config.ROW_ERROR_CONTEXT_CHARS > end
            ):
                cut = error.start()
                if "\n" not in text[cut:end] and count(text[start:cut]) <= settings.tool_tokens:
                    end = cut
                    break
            embed = True
            if error.end() > end:
                break
            error = next(errors, None)
        windows.append((start, end, "tool", parts, "pending" if embed else "skipped"))
        start = end
    return windows


def _dialog_windows(text: str, settings: ChunkSettings, count: Count, prefix: str) -> list[_Window]:
    start, end = _trim(text, 0, len(text))
    if start >= end:
        return []
    width = max(1, EMBED_CHARS - len(prefix) - 1)
    if len(text) <= width and count(text) <= settings.split_tokens:
        return [(0, len(text), "dialog", (), "pending")]

    # Keep the usual paragraph boundaries when the actual slices fit. Separators,
    # padding restored by _cover, and non-uniform token density can invalidate estimates.
    budget = settings.dialog_tokens
    windows = _cover(
        [
            (s, e, "dialog", (), "pending")
            for s, e in _prose_windows(text, start, end, settings, count)
        ],
        len(text),
    )
    if all(e - s <= width and count(text[s:e]) <= budget for s, e, *_ in windows):
        return windows

    # Repack the entire field to avoid a tiny extra row at each overflowing boundary.
    windows = []
    pos = previous_end = 0
    need = budget * settings.overlap_percent / 100
    while pos < len(text):
        stop = _fit_end(text, pos, min(pos + width, len(text)), budget, count)
        if stop <= previous_end:
            pos = previous_end
            continue
        if stop < len(text):
            lower = max(previous_end, pos + (stop - pos) // 2)
            for sep in ("\n\n", "\n", " "):
                match = text.rfind(sep, lower, stop)
                if match >= 0 and count(text[pos : match + len(sep)]) <= budget:
                    stop = match + len(sep)
                    break
        windows.append((pos, stop, "dialog", (), "pending"))
        if stop == len(text):
            break
        previous_end = stop
        pos = _overlap_start(text, pos, stop, need, count) if need else stop
    return windows


def _attachment_windows(
    text: str, item: Mapping[str, Any], settings: ChunkSettings, count: Count
) -> list[_Window]:
    """Markdown sections merged to section_min..section_max tokens, code blocks and tables
    whole; an image description is one row."""
    name = (_attachment_name(dict(item)),)
    if item.get("type") == "image":
        s, e = _trim(text, 0, len(text))
        return [(s, e, "attachment", name, "pending")] if s < e else []
    budget = settings.section_max_tokens
    pieces = []
    for s, e, level, heading in _sections(text):
        parts = (*name, " > ".join(heading)) if heading else name
        size = count(text[s:e])
        if size <= budget:
            pieces.append(_Piece({}, "", s, e, size, "attachment", parts, level=level))
            continue
        units = []
        for bs, be, atomic in _blocks(text, s, e):
            if atomic:  # code blocks and tables stay whole
                units.append((bs, be, count(text[bs:be])))
            else:
                units.extend(_units(text, [(bs, be)], budget, count))
        for n, (ws, we, tokens) in enumerate(_greedy(units, budget)):
            pieces.append(_Piece({}, "", ws, we, tokens, "attachment", parts,
                                 level=level if n == 0 else 0))  # fmt: skip
    return [
        (group[0].start, group[-1].end, "attachment", group[0].parts, "pending")
        for group in _merge(pieces, budget, at_level=settings.section_min_tokens)
    ]


def _attachment_meta(item: Mapping[str, Any], **changes: Any) -> MessageAttachment:
    """The attachment JSON of a row: the item without its text (rows hold the text)."""
    fields = {k: v for k, v in item.items() if k not in ("text", "inline_text")}
    return MessageAttachment.model_validate({**fields, **changes})


class _Rows:
    """Rows of one message, in field order."""

    def __init__(self, base: Mapping[str, Any], count: Count) -> None:
        self.base = dict(base)
        self.time = _time(base["chat_time"])
        self.count = count
        self.rows: list[Message] = []

    def add(
        self,
        path: str,
        text: str,
        windows: list[_Window],
        **extra: Any,
    ) -> None:
        for start, end, kind, parts, status in _cover(windows, len(text)):
            prefix = " | ".join(part for part in (self.time, self.base["role"], *parts) if part)
            # Apply the hard limit after _cover restores whitespace. Code declarations
            # and atomic attachment blocks can exceed every earlier split boundary.
            width = max(1, end - start)
            if status == "pending":
                prefix = prefix[: EMBED_CHARS // 4]
                width = EMBED_CHARS - len(prefix) - 1
            for left in range(start, max(start + 1, end), width):
                right = min(left + width, end)
                content = text[left:right]
                self.rows.append(
                    Message(
                        id=new_row_id(),
                        **self.base,
                        chunk_kind=kind,
                        prefix=prefix,
                        source_path=path,
                        source_start=left,
                        source_end=right,
                        content=content,
                        token_count=self.count(content) if content else 0,
                        embed_status=status,
                        **extra,
                    )
                )

    def attachment(
        self,
        index: int,
        item: Mapping[str, Any],
        text: str | None,
        settings: ChunkSettings,
        **extra: Any,
    ) -> None:
        """The rows of one attachment's text, or its placeholder while it has none."""
        path = f"/attachments/{index}/text"
        windows = _attachment_windows(text, item, settings, self.count) if text else []
        if windows:
            meta = _attachment_meta(item, status="done")
            self.add(path, text, windows, attachment=meta, **extra)
            return
        name = (_attachment_name(dict(item)),)
        self.add(path, "", [(0, 0, "attachment", name, "skipped")],
                 attachment=_attachment_meta(item), **extra)  # fmt: skip


def message_rows(
    message: Mapping[str, Any],
    *,
    calls: Mapping[str, Mapping[str, Any]] | None = None,
    settings: ChunkSettings | None = None,
    count: Count | None = None,
) -> list[Message]:
    """The rows of one message, in field order: /content, each call's arguments, each
    attachment. `message` carries MESSAGE_FIELDS (turn_seq assigned) and its content,
    tool_calls, tool_call_id and attachments; `calls` are the tool calls of earlier messages
    by id, naming the call a tool reply answers."""
    if not produces_rows(message):
        return []
    settings = settings or ChunkSettings.from_limits()
    count = count or _count_tokens
    rows = _Rows({name: message.get(name) for name in MESSAGE_FIELDS}, count)
    text = message.get("content") or ""
    own = {call.get("id"): call for call in message.get("tool_calls") or []}
    extra: dict[str, Any] = {}
    if message["role"] == "tool":
        call_id = message.get("tool_call_id")
        call = (calls or {}).get(call_id) or own.get(call_id) or {}
        extra = {"tool_name": (call.get("function") or {}).get("name"), "tool_call_id": call_id}
        # Bound even a pathological tool name, reserving space for the diagnostic.
        parts = tuple(part[: config.ROW_TOOL_PART_CHARS] for part in _tool_parts(dict(call)))
        prefix = " | ".join((rows.time, "tool", *parts))
        windows = _tool_windows(text, settings, count, parts, prefix)
    elif _has_code(text):
        windows = _code_windows(text, settings, ())
    else:
        prefix = " | ".join(part for part in (rows.time, message["role"]) if part)
        windows = _dialog_windows(text, settings, count, prefix)
    if not windows and not own and not message.get("attachments"):
        kind = "tool" if message["role"] == "tool" else "dialog"
        windows = [(0, len(text), kind, (), "skipped")]
    rows.add("/content", text, windows, **extra)
    for index, call in enumerate(message.get("tool_calls") or []):
        function = call.get("function") or {}
        arguments = function.get("arguments") or ""
        rows.add(
            f"/tool_calls/{index}/function/arguments",
            arguments,
            [(0, len(arguments), "tool", _tool_parts(dict(call)), "skipped")],
            tool_name=function.get("name"),
            tool_call_id=call.get("id"),
        )
    for index, item in enumerate(message.get("attachments") or []):
        text = item.get("text") if item.get("status") == "done" else None
        rows.attachment(index, item, text, settings, **extra)
    return rows.rows


def attachment_text_rows(
    placeholder: Message,
    text: str,
    locations: Sequence[Any] = (),
    *,
    settings: ChunkSettings | None = None,
    count: Count | None = None,
) -> list[Message]:
    """The rows of an attachment's parsed text, built from its placeholder row: the first
    keeps the placeholder's id (it replaces it), the rest are new; each carries the attachment
    JSON marked done and the placeholder's turn vector."""
    settings = settings or ChunkSettings.from_limits()
    builder = _Rows(placeholder.model_dump(include=set(MESSAGE_FIELDS)), count or _count_tokens)
    item = {**placeholder.attachment.model_dump(), "locations": list(locations), "error": None}
    index = int(placeholder.source_path.split("/")[2])
    builder.attachment(index, item, text, settings, tool_name=placeholder.tool_name,
                       tool_call_id=placeholder.tool_call_id)  # fmt: skip
    rows = builder.rows
    turn = {
        "turn_embedding": placeholder.turn_embedding,
        "turn_embed_status": placeholder.turn_embed_status,
        "turn_embed_attempt": placeholder.turn_embed_attempt,
    }
    rows = [row.model_copy(update=turn) for row in rows]
    rows[0] = rows[0].model_copy(update={"id": placeholder.id, "chunk_seq": placeholder.chunk_seq})
    return rows


def rows_of_messages(
    messages: Sequence[Mapping[str, Any]],
    *,
    settings: ChunkSettings | None = None,
    count: Count | None = None,
) -> list[Message]:
    """The rows of messages of one conversation in message_seq order; a tool reply finds its
    call among the earlier messages."""
    settings = settings or ChunkSettings.from_limits()
    count = count or _count_tokens
    calls: dict[str, Mapping[str, Any]] = {}
    out: list[Message] = []
    for message in messages:
        out.extend(message_rows(message, calls=calls, settings=settings, count=count))
        calls.update(
            {call["id"]: call for call in message.get("tool_calls") or [] if call.get("id")}
        )
    return out
