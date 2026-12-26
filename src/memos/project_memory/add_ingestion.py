"""Normalize trajectory input and compare sources during Add acceptance."""

from __future__ import annotations

import hashlib
import json
import re

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfoNotFoundError

from memos.exceptions import MemOSError
from memos.project_memory._input_language import INPUT_TERMS

from .add_injection import is_memory_tool, strip_injection
from .views import default_timezone


if TYPE_CHECKING:
    from collections.abc import Callable


# RFC 3339 date-time (ISO 8601 profile): date, `T` / `t` / space, time to seconds, an optional
# fraction of any precision (milli-, micro-, nanoseconds; beyond microseconds is truncated),
# `Z`, ±hh:mm or ±hhmm; without an offset the time is naive (PROJECT_MEMORY_NAIVE_TZ).
_DATE_TIME = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})(?:[.,](\d+))?"
    r"(?:([Zz])|([+-])(\d{2}):?(\d{2}))?"
)


class AddRequestError(MemOSError):
    """Stable request error consumed by the existing Add HTTP adapter."""

    def __init__(self, reason: str, detail: str, status_code: int = 422) -> None:
        super().__init__(detail)
        self.reason = reason
        self.status_code = status_code


_BASE64_ALPHABET = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/=")


def _encoded(data: str) -> bool:
    """FileContentParser's base64 heuristic: a data URL, or a long run of base64 characters."""
    return data.startswith("data:") or (len(data) > 100 and set(data[:100]) <= _BASE64_ALPHABET)


def _attachment(index: int, part: dict[str, Any]) -> dict[str, Any] | None:
    """The messages.attachments item of an image or file part; None for any other part.

    Pending items are parsed in the background (add_attachments): an http(s) or
    data:image;base64 image, a file URL. A file whose text the gateway already parsed is done
    on arrival. Other image addresses, an uploaded file id, encoded file data and audio are
    kept as unsupported references.
    """
    from memos.mem_reader.read_multi_modal.image_parser import is_sendable_image_url

    kind = part.get("type")
    if kind == "image_url":
        image = part.get("image_url")
        url = image.get("url") if isinstance(image, dict) else image
        url = url if isinstance(url, str) else ""
        status = "pending" if url and is_sendable_image_url(url) else "unsupported"
        return {"part_index": index, "type": "image", "url": url or None, "status": status}
    if kind == "file":
        file = part.get("file") if isinstance(part.get("file"), dict) else {}
        data = file.get("file_data") if isinstance(file.get("file_data"), str) else ""
        item = {
            "part_index": index,
            "type": "file",
            "file_id": file.get("file_id") or None,
            "filename": file.get("filename") or None,
        }
        location = data[1:] if data.startswith("@") else data
        if location.startswith(("http://", "https://")):
            return {**item, "url": location, "status": "pending"}
        if data and not _encoded(data):
            return {**item, "inline_text": data, "status": "done", "text": data}
        return {**item, "status": "unsupported"}
    if kind == "input_audio":
        audio = part.get("input_audio") if isinstance(part.get("input_audio"), dict) else {}
        name = f"audio.{audio['format']}" if isinstance(audio.get("format"), str) else None
        return {"part_index": index, "type": "file", "filename": name, "status": "unsupported",
                "error": "input_audio is not supported"}  # fmt: skip
    return None


def _message_parts(value: Any) -> tuple[list[str], list[dict[str, Any]]]:
    """The text parts in order, and the image and file parts as attachments."""
    if isinstance(value, str):
        return [value], []
    parts = [value] if isinstance(value, dict) else value if isinstance(value, list) else []
    texts, attachments = [], []
    for index, part in enumerate(parts):
        if not isinstance(part, dict):
            continue
        if part.get("type") == "text" and isinstance(part.get("text"), str):
            texts.append(part["text"])
        elif (item := _attachment(index, part)) is not None:
            attachments.append(item)
    return texts, attachments


def attachment_refs(attachments: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """What the source fingerprint covers of each attachment: its reference (type, address,
    file id, name or inline text), never its parse result."""
    keys = ("type", "url", "file_id", "filename", "inline_text")
    return [{key: item.get(key) for key in keys} for item in attachments]


def parse_chat_time(value: Any, now: datetime) -> datetime:
    """chat_time as a UTC datetime: an RFC 3339 date-time to seconds, with an optional
    fraction (milliseconds or finer; beyond microseconds is truncated), naive ones in
    PROJECT_MEMORY_NAIVE_TZ; missing means the acceptance time. Anything else (a date, a
    relative phrase such as "yesterday", a number) is 422 INVALID_PARAM."""
    if value is None or value == "":
        return now
    try:
        if isinstance(value, datetime):
            parsed = value
        else:
            match = _DATE_TIME.fullmatch(value) if isinstance(value, str) else None
            if match is None:
                raise ValueError("not an RFC 3339 date-time")
            year, month, day, hour, minute, second = (int(match[i]) for i in range(1, 7))
            micro = int((match[7] or "0")[:6].ljust(6, "0"))
            if match[8]:
                zone = timezone.utc
            elif match[9]:
                if int(match[11]) >= 60:
                    raise ValueError("invalid UTC offset")
                sign = -1 if match[9] == "-" else 1
                zone = timezone(sign * timedelta(hours=int(match[10]), minutes=int(match[11])))
            else:
                zone = None
            parsed = datetime(year, month, day, hour, minute, second, micro, tzinfo=zone)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=default_timezone())
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError, ZoneInfoNotFoundError) as exc:
        raise AddRequestError(
            "INVALID_PARAM",
            "chat_time must be an RFC 3339 date-time such as 2026-11-19T10:00:00Z or "
            "2026-11-19T10:00:00.123Z",
        ) from exc


def message_fingerprint(message: dict[str, Any]) -> str:
    """Compare a replay's raw source with the persisted row; parse results are mutable."""
    content = {key: message.get(key) for key in ("role", "content", "tool_calls", "tool_call_id")}
    if message.get("attachments"):
        content["attachments"] = attachment_refs(message["attachments"])
    return hashlib.sha256(
        json.dumps(content, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def _contains_nul(value: Any) -> bool:
    if isinstance(value, str):
        return "\x00" in value
    if isinstance(value, dict):
        return any(_contains_nul(key) or _contains_nul(item) for key, item in value.items())
    if isinstance(value, list | tuple):
        return any(_contains_nul(item) for item in value)
    return False


def _reject_nul(value: Any, field: str, position: int) -> None:
    if _contains_nul(value):
        raise AddRequestError("INVALID_PARAM", f"message {position + 1} {field} contains a NUL")


def _tool_calls(value: Any, position: int) -> list[dict[str, Any]] | None:
    if value is None:
        return None
    if not isinstance(value, list):
        raise AddRequestError("INVALID_PARAM", "tool_calls must be a list")
    calls = []
    for call in value:
        function = call.get("function") if isinstance(call, dict) else None
        if (
            not isinstance(function, dict)
            or not isinstance(call.get("id"), str)
            or not call["id"]
            or call.get("type") != "function"
            or not isinstance(function.get("name"), str)
            or not function["name"]
            or not isinstance(function.get("arguments"), str)
        ):
            raise AddRequestError(
                "INVALID_PARAM", "tool call requires id, name and string arguments"
            )
        calls.append(
            {**call, "function": {**function, "arguments": strip_injection(function["arguments"])}}
        )
    _reject_nul(calls, "tool_calls", position)
    return calls


def _raw_part(value: Any) -> bool:
    """A role-less content part (`memory_content` / `doc_path` and pure input items): personal
    memory reads it, project acceptance ignores it."""
    return isinstance(value, dict) and "role" not in value and isinstance(value.get("type"), str)


def _strip_tool_replies(
    messages: list[dict[str, Any]],
    reply_names: dict[str, Any],
    prior_tools: Callable[[list[str]], dict[str, str]] | None,
) -> None:
    # Match against prior calls in the same order as the row writer. A standalone
    # reply may carry its tool name directly. An empty reply produces no text row.
    calls: dict[str, str] = {}
    unmatched = []
    for message in messages:
        if message["role"] == "tool":
            call_id = message["tool_call_id"]
            name = calls.get(call_id, reply_names[message["message_id"]])
            if is_memory_tool(name):
                message["content"] = ""
            elif not name and message["content"]:
                unmatched.append(message)
        if message["role"] == "assistant":
            for call in message["tool_calls"] or []:
                calls[call["id"]] = call["function"]["name"]
    if unmatched and prior_tools is not None:
        earlier = prior_tools(sorted({m["tool_call_id"] for m in unmatched}))
        for message in unmatched:
            if is_memory_tool(earlier.get(message["tool_call_id"])):
                message["content"] = ""


def normalize_turns(
    raw_messages: Any,
    task_id: str,
    now: datetime,
    *,
    prior_tools: Callable[[list[str]], dict[str, str]] | None = None,
) -> list[list[dict[str, Any]]]:
    """Normalize one request into one Turn while retaining the original message boundaries.

    Sort fully timed requests by chat_time with input order as the tie-breaker.
    Preserve whole turns when only some messages have timestamps. Tool calls stay
    on the message that supplied them, and replies keep the caller's tool_call_id.
    """
    if not isinstance(raw_messages, list):
        raise AddRequestError("INVALID_PARAM", "messages must be a list")
    messages: list[dict[str, Any]] = []
    missing_times: set[str] = set()
    message_ids: set[str] = set()
    reply_names = {}
    for position, raw in enumerate(raw_messages):
        if _raw_part(raw):
            continue
        if not isinstance(raw, dict):
            raise AddRequestError("INVALID_PARAM", "message must be an object")
        role = raw.get("role")
        if not isinstance(role, str) or role not in {"user", "assistant", "tool", "system"}:
            raise AddRequestError("INVALID_PARAM", "unsupported message role")
        message_id = (
            raw.get("message_id")
            or raw.get("id")
            or str(uuid5(NAMESPACE_URL, f"memos:project-add:{task_id}:{position}"))
        )
        if not isinstance(message_id, str) or not message_id.strip() or message_id in message_ids:
            raise AddRequestError(
                "MESSAGE_ID_CONFLICT", "message IDs must be unique in a request", 409
            )
        message_ids.add(message_id)
        if raw.get("chat_time") in (None, ""):
            missing_times.add(message_id)
        texts, attachments = _message_parts(raw.get("content"))
        text = "\n".join(texts)
        message = {
            "message_id": message_id,
            "role": role,
            "content": text,
            "tool_calls": raw.get("tool_calls"),
            "tool_call_id": raw.get("tool_call_id"),
            "attachments": attachments,
            "chat_time": parse_chat_time(raw.get("chat_time"), now),
        }
        if role == "tool":
            if not isinstance(message["tool_call_id"], str) or not message["tool_call_id"]:
                raise AddRequestError("INVALID_PARAM", "tool message requires tool_call_id")
            reply_names[message_id] = raw.get("name") or raw.get("tool_name")
        if (
            role != "tool"
            and not message["content"]
            and not message["tool_calls"]
            and not attachments
        ):
            # A tool reply is identified by its tool_call_id, not its text: exec_command can
            # succeed without printing anything, and an empty output is still a valid reply.
            raise AddRequestError("INVALID_PARAM", "message content cannot be empty")
        message["tool_calls"] = _tool_calls(message["tool_calls"], position)
        output = role == "tool" or (
            role == "assistant" and text.startswith(INPUT_TERMS["output_marker"])
        )
        if len(texts) > 1 and "team_memory" in text.lower() and "</team_memory" not in text.lower():
            # An unclosed injection in one text part cannot consume its siblings.
            message["content"] = "\n".join(strip_injection(t, output=output) for t in texts)
        else:
            message["content"] = strip_injection(text, output=output)
        for field in ("message_id", "tool_call_id", "attachments"):
            _reject_nul(message[field], field, position)
        if role != "tool":
            _reject_nul(message["content"], "content", position)
        if role == "tool" and ("\x00" in message["content"] or r"\x00" in message["content"]):
            # PostgreSQL text cannot hold NUL. Escape backslashes in the same representation
            # so a literal \x00 cannot collide with a NUL during replay.
            message["content"] = message["content"].replace("\\", r"\\").replace("\x00", r"\x00")
        messages.append(message)
    if not any(message["role"] != "system" for message in messages):
        raise AddRequestError("INVALID_PARAM", "messages must include project trajectory content")
    if not missing_times:
        messages.sort(key=lambda message: message["chat_time"])
    elif len(missing_times) < len(messages):
        # A missing timestamp is stored as acceptance time. Sorting it independently
        # could move a user behind their own historical reply or split a tool exchange.
        turns = []
        for message in messages:
            if not turns or message["role"] == "user":
                turns.append([])
            turns[-1].append(message)
        turns.sort(
            key=lambda turn: min(
                (m["chat_time"] for m in turn if m["message_id"] not in missing_times), default=now
            )
        )
        messages = [message for turn in turns for message in turn]
    if reply_names:
        _strip_tool_replies(messages, reply_names, prior_tools)
    return [messages]


def turn_source(turn: list[dict[str, Any]]) -> dict[str, Any]:
    """Ignore raw system context when determining the Turn identity and boundary."""
    return next(message for message in turn if message["role"] != "system")
