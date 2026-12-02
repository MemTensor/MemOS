"""Normalize and fingerprint trajectory input before its acceptance transaction."""

from __future__ import annotations

import hashlib
import json
import os
import re

from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any
from uuid import NAMESPACE_URL, uuid5

from memos.exceptions import MemOSError


if TYPE_CHECKING:
    from collections.abc import Iterator


_INJECTION_TAG = re.compile(
    r"<(memos_context|project_index)\b[^>]*>|</(memos_context|project_index)>", re.IGNORECASE
)
_TIMEZONE_OFFSET = re.compile(r"([+-])(\d{2}):(\d{2})")
# RFC 3339 date-time (ISO 8601 profile): date, `T` / `t` / space, time with seconds, optional
# fraction, `Z` or ±hh:mm; without an offset the time is naive (PROJECT_MEMORY_NAIVE_TZ).
_DATE_TIME = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})[Tt ](\d{2}):(\d{2}):(\d{2})(?:\.(\d+))?"
    r"(?:([Zz])|([+-])(\d{2}):(\d{2}))?"
)


class AddRequestError(MemOSError):
    """Stable request error consumed by the existing Add HTTP adapter."""

    def __init__(self, reason: str, detail: str, status_code: int = 422) -> None:
        super().__init__(detail)
        self.reason = reason
        self.status_code = status_code


def strip_injection(text: str) -> str:
    """Remove only closed, marked injection blocks, preserving adjacent original text."""
    stacks: dict[str, list[int]] = {}
    spans: list[tuple[int, int]] = []
    for match in _INJECTION_TAG.finditer(text):
        name = (match[1] or match[2]).lower()
        stack = stacks.setdefault(name, [])
        if match[1]:
            stack.append(match.start())
        elif stack:
            spans.append((stack.pop(), match.end()))
    pieces = []
    end = 0
    for start, stop in sorted(spans):
        if start >= end:
            pieces.append(text[end:start])
        end = max(end, stop)
    pieces.append(text[end:])
    return "".join(pieces)


def _message_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "\n".join(
            part["text"]
            for part in value
            if isinstance(part, dict)
            and part.get("type") == "text"
            and isinstance(part.get("text"), str)
        )
    return ""


def _naive_zone() -> timezone:
    offset = os.getenv("PROJECT_MEMORY_NAIVE_TZ", "+00:00").strip()
    match = _TIMEZONE_OFFSET.fullmatch(offset)
    if match is None or int(match[3]) >= 60:
        raise ValueError("invalid configured UTC offset")
    sign = -1 if match[1] == "-" else 1
    return timezone(sign * timedelta(hours=int(match[2]), minutes=int(match[3])))


def parse_chat_time(value: Any, now: datetime) -> datetime:
    """chat_time as a UTC datetime: an RFC 3339 date-time, naive ones in
    PROJECT_MEMORY_NAIVE_TZ; missing means the acceptance time. Anything else (a date, a
    relative phrase such as "昨天", a number) is 422 INVALID_PARAM."""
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
            parsed = parsed.replace(tzinfo=_naive_zone())
        return parsed.astimezone(timezone.utc)
    except (TypeError, ValueError, OverflowError) as exc:
        raise AddRequestError(
            "INVALID_PARAM",
            "chat_time must be an ISO 8601 (RFC 3339) date-time such as 2026-11-19T10:00:00Z",
        ) from exc


def message_fingerprint(message: dict[str, Any]) -> str:
    """content_sha256: role, content, tool_calls and tool_call_id; a replay with the same
    message id must carry the same source."""
    content = {key: message.get(key) for key in ("role", "content", "tool_calls", "tool_call_id")}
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


def _project_messages(raw_messages: list[Any]) -> Iterator[tuple[int, str, Any]]:
    """A tool result owns its invocation. Preserve the caller's result ID and input order."""
    pending = {}
    matched = set()
    inputs = {}
    for pos, msg in enumerate(raw_messages):
        if not isinstance(msg, dict) or _raw_part(msg):
            continue
        if msg.get("role") == "user":
            pending.clear()
        elif msg.get("role") == "assistant" and msg.get("tool_calls"):
            _tool_calls(msg["tool_calls"], pos)
            for call in msg["tool_calls"]:
                pending[call["id"]] = (pos, call)
        elif (
            msg.get("role") == "tool"
            and isinstance(cid := msg.get("tool_call_id"), str)
            and cid in pending
        ):
            owner, inputs[pos] = pending.pop(cid)
            matched.add((owner, cid))

    for position, raw in enumerate(raw_messages):
        if _raw_part(raw):
            continue
        if isinstance(raw, dict) and raw.get("role") == "assistant" and raw.get("tool_calls"):
            if raw.get("content"):
                yield position, "", {**raw, "tool_calls": None}
            for index, call in enumerate(raw["tool_calls"]):
                if (position, call["id"]) in matched:
                    continue
                # Calls without an output still constitute a tool message with empty content.
                single = len(raw["tool_calls"]) == 1 and not raw.get("content")
                yield (
                    position,
                    f":tool:{index}",
                    {
                        **raw,
                        "role": "tool",
                        "id": None,
                        "message_id": (raw.get("message_id") or raw.get("id")) if single else None,
                        "content": "",
                        "tool_calls": [call],
                        "tool_call_id": call["id"],
                    },
                )
            continue
        elif isinstance(raw, dict) and raw.get("role") == "tool":
            cid = raw.get("tool_call_id")
            _reject_nul(cid, "tool_call_id", position)
            if position in inputs and not raw.get("tool_calls"):
                raw = {**raw, "tool_calls": [inputs[position]]}
            if not raw.get("tool_calls"):
                raise AddRequestError(
                    "INVALID_PARAM", "tool message requires the invocation name and arguments"
                )
            own = _tool_calls(raw["tool_calls"], position)
            if len(own) != 1 or own[0]["id"] != cid:
                raise AddRequestError(
                    "INVALID_PARAM", "tool message must contain its own single invocation"
                )
        yield position, "", raw


def normalize_turns(raw_messages: Any, task_id: str, now: datetime) -> list[list[dict[str, Any]]]:
    """The request's messages in chat_time order, grouped around user message boundaries.

    Tool results are paired with their calls on the input order; the messages are then
    stable-sorted by chat_time, so equal times keep the caller's order and message_seq does
    not depend on the upload order. The speaker fields of the multi-member design (role_id,
    role_name, experience_notes) are not read: the caller is the request's user and an Agent
    writes its notes into content.
    """
    if not isinstance(raw_messages, list):
        raise AddRequestError("INVALID_PARAM", "messages must be a list")
    messages: list[dict[str, Any]] = []
    message_ids: set[str] = set()
    for position, id_suffix, raw in _project_messages(raw_messages):
        if not isinstance(raw, dict):
            raise AddRequestError("INVALID_PARAM", "message must be an object")
        role = raw.get("role")
        if not isinstance(role, str) or role not in {"user", "assistant", "tool", "system"}:
            raise AddRequestError("INVALID_PARAM", "unsupported message role")
        message_id = (
            raw.get("message_id")
            or raw.get("id")
            or str(uuid5(NAMESPACE_URL, f"memos:project-add:{task_id}:{position}{id_suffix}"))
        )
        if not isinstance(message_id, str) or not message_id.strip() or message_id in message_ids:
            raise AddRequestError(
                "MESSAGE_ID_CONFLICT", "message IDs must be unique in a request", 409
            )
        message_ids.add(message_id)
        message = {
            "message_id": message_id,
            "role": role,
            "content": _message_text(raw.get("content")),
            "tool_calls": raw.get("tool_calls"),
            "tool_call_id": raw.get("tool_call_id"),
            "chat_time": parse_chat_time(raw.get("chat_time"), now),
        }
        if role == "tool" and not message["tool_call_id"]:
            raise AddRequestError("INVALID_PARAM", "tool message requires tool_call_id")
        if not message["content"] and not message["tool_calls"]:
            raise AddRequestError("INVALID_PARAM", "message content cannot be empty")
        message["tool_calls"] = _tool_calls(message["tool_calls"], position)
        message["content"] = strip_injection(message["content"])
        for field in ("message_id", "tool_call_id"):
            _reject_nul(message[field], field, position)
        if role != "tool":
            _reject_nul(message["content"], "content", position)
        message["content_sha256"] = message_fingerprint(message)
        if role == "tool" and "\x00" in message["content"]:
            # PostgreSQL text cannot hold NUL. Escape backslashes to preserve literal escapes
            # in this body, and retain the source fingerprint for replay and conflict checks.
            message["content"] = message["content"].replace("\\", r"\\").replace("\x00", r"\x00")
        messages.append(message)
    return _group_turns(sorted(messages, key=lambda message: message["chat_time"]))


def _group_turns(messages: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    """Leading system messages join the first Turn; every later user message starts one."""
    turns: list[list[dict[str, Any]]] = []
    leading_system: list[dict[str, Any]] = []
    for message in messages:
        if message["role"] == "system" and not turns:
            leading_system.append(message)
            continue
        if not turns:
            turns.append(leading_system)
        elif message["role"] == "user":
            turns.append([])
        turns[-1].append(message)
    if not turns:
        raise AddRequestError("INVALID_PARAM", "messages must include project trajectory content")
    return turns


def turn_source(turn: list[dict[str, Any]]) -> dict[str, Any]:
    """Ignore raw system context when determining the Turn identity and boundary."""
    return next(message for message in turn if message["role"] != "system")
