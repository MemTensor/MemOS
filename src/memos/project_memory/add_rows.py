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
(`memos.project_dbs.message_rows`). A blank field has no row, and a message without any row (a
system message, or nothing left once injected blocks were removed) takes no turn.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any
from uuid import uuid4

from memos.project_dbs.item import Message, MessageAttachment

from .add_chunks import (
    _DIFF_FILE,
    _ERROR,
    _NEWLINE,
    ChunkSettings,
    _attachment_name,
    _blocks,
    _code_pieces,
    _count_tokens,
    _greedy,
    _has_code,
    _merge,
    _non_space,
    _Piece,
    _prose_windows,
    _sections,
    _spans,
    _time,
    _tool_parts,
    _trim,
    _units,
)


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
    """Whether a message is stored: not a system message, and some text, call or attachment
    is left once injected blocks were removed."""
    if message.get("role") == "system":
        return False
    return bool(
        (message.get("content") or "").strip()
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
    pieces = []
    for s, e, files in _code_pieces(text, 0, len(text)):
        size = _non_space(text[s:e])
        windows = [(s, e, size)]
        if size > budget:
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


def _tool_windows(
    text: str, settings: ChunkSettings, count: Count, parts: tuple[str, ...]
) -> list[_Window]:
    if _DIFF_FILE.search(text):
        return _code_windows(text, settings, parts)
    start, end = _trim(text, 0, len(text))
    if start >= end:
        return []
    if count(text[start:end]) <= settings.tool_tokens:
        windows = [(start, end, 0)]
    else:
        lines = _units(text, _spans(text, start, end, _NEWLINE), settings.tool_tokens, count)
        windows = _greedy(lines, settings.tool_tokens)
    last = len(windows) - 1
    return [
        (s, e, "tool", parts,
         "pending" if index in (0, last) or _ERROR.search(text, s, e) else "skipped")
        for index, (s, e, _) in enumerate(windows)
    ]  # fmt: skip


def _dialog_windows(text: str, settings: ChunkSettings, count: Count) -> list[_Window]:
    start, end = _trim(text, 0, len(text))
    if start >= end:
        return []
    if count(text[start:end]) <= settings.split_tokens:
        return [(start, end, "dialog", (), "pending")]
    return [
        (s, e, "dialog", (), "pending")
        for s, e in _prose_windows(text, start, end, settings, count)
    ]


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
            content = text[start:end]
            prefix = " | ".join(part for part in (self.time, self.base["role"], *parts) if part)
            self.rows.append(
                Message(
                    id=new_row_id(),
                    **self.base,
                    chunk_kind=kind,
                    prefix=prefix,
                    source_path=path,
                    source_start=start,
                    source_end=end,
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
        windows = _tool_windows(text, settings, count, _tool_parts(dict(call)))
    elif _has_code(text):
        windows = _code_windows(text, settings, ())
    else:
        windows = _dialog_windows(text, settings, count)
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
