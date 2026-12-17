"""Independent input copies for Decision and Timeline, before any window is sized."""

from __future__ import annotations

import re

from dataclasses import dataclass
from itertools import chain, groupby

from .common import (
    _EXPERIENCE_NOTE,
    _OMITTED,
    _ROLE_AGENT,
    _ROLE_MEMBER,
    _attachment_inputs,
    _group_ceiling,
    _InputText,
    _json_size,
    _member_excerpt,
    _turn_order,
)
from .excerpts import _blocks


def reading_turns(messages: list[dict]) -> list[list[dict]]:
    """Group before filtering so a missing tool row cannot move a turn boundary."""
    turns = []
    for _, group in groupby(messages, key=lambda m: m.get("turn_id") or m["message_id"]):
        source = list(group)
        rows = []
        for msg in source:
            role = msg["role"]
            content = msg.get("content") or ""
            if role in _ROLE_AGENT:
                content = _EXPERIENCE_NOTE.sub("", content)
            elif role not in _ROLE_MEMBER:
                continue
            attached = _attachment_inputs(msg)
            if not content.strip() and not attached:
                continue
            row = {"id": str(msg["message_id"]), "role": role, "content": content}
            if attached:
                row["attachments"] = attached
            if msg.get("role_name"):
                row["speaker"] = msg["role_name"]
            rows.append(row)
        if rows:
            turns.append((_turn_order(source[0]), rows))
    turns.sort(key=lambda pair: pair[0])
    return [rows for _, rows in turns]


@dataclass
class ReadingWindow:
    rows: list[dict]
    prior: list[dict]
    clipped: list[str]


_RULE = re.compile(
    r"采用|改为|统一|决定|必须|不得|方案|例外|不变|仅限|撤回|按.{0,16}(来|做|执行)|"
    r"\b(?:adopt|instead|must|except|option|default|unchanged|agreed)\b",
    re.I,
)
_REFERENCE = re.compile(r"附件|下面|以下|如下|配置为|\b(?:attached|below|following)\b", re.I)
_ARTIFACT = re.compile(
    r'^\s*(?:[|{}\[]|"[^"]+"\s*:|diff --git|@@|[+-]{1,3}\s|'
    r'\d{4}-\d\d-\d\d[T ]|(?:INFO|DEBUG|ERROR|WARN|TRACE)\b|Traceback|File ")'
)


def _parts(text: str, signal: re.Pattern) -> list[tuple[int, str]]:
    """Group adjacent lines by priority. A reference protects the following data block."""
    fences = iter((a, b) for rank, a, b in _blocks(text) if rank == 2)
    start, end = next(fences, (len(text), len(text)))
    offset = 0
    reference = False
    lines = []
    for line in text.splitlines(keepends=True):
        if offset >= end:
            start, end = next(fences, (len(text), len(text)))
        fenced = start <= offset < end
        if fenced or _ARTIFACT.match(line):
            rank = 2 if reference else 0
        elif line.strip().startswith(("```", "~~~")) or not line.strip():
            rank = 2 if reference else 1
        else:
            reference = bool(_REFERENCE.search(line))
            rank = 2 if reference or signal.search(line) else 1
        lines.append((rank, line))
        offset += len(line)
    return [
        (rank, "".join(line for _, line in group))
        for rank, group in groupby(lines, key=lambda v: v[0])
    ]


def _excerpt(text: str, target: int, floor: int, signal: re.Pattern) -> str:
    """Spend the cut on artifacts, then ordinary paragraphs, before evidence."""
    parts = _parts(text, signal)
    sizes = [_json_size(part) - 2 for _, part in parts]
    excess = sum(sizes) - target
    remaining = len(text) - floor
    for index in sorted(range(len(parts)), key=lambda i: (parts[i][0], -sizes[i])):
        if excess <= 0 or remaining <= 0:
            break
        rank, body = parts[index]
        minimum = max(len(_OMITTED) + 2, len(body) - remaining)
        if minimum >= len(body):
            continue
        shortened = _member_excerpt(body, max(minimum, sizes[index] - excess), minimum)
        parts[index] = (rank, shortened)
        excess -= sizes[index] - (_json_size(shortened) - 2)
        remaining -= len(body) - len(shortened)
    result = "".join(value for _, value in parts)
    # Many tiny alternating blocks can cost more in omission markers than they save.
    return _member_excerpt(text, target, floor) if excess > 0 and remaining > 0 else result


def _clip(rows: list[dict], limit: int) -> list[str]:
    excess = _json_size([[], rows]) - limit
    if excess <= 0:
        return []
    groups: dict[int, list[_InputText]] = {}
    for row in rows:
        text = row["content"]
        member = row["role"] in _ROLE_MEMBER
        priority = 3 if member else 1
        if _RULE.search(text):
            priority = 4
        groups.setdefault(priority, []).append(_InputText(row["id"], row, "content"))
        for item in row.get("attachments", []):
            rank = 4 if _REFERENCE.search(text) else 0
            groups.setdefault(rank, []).append(_InputText(row["id"], item, "text"))
    changed = {}
    for priority in sorted(groups):
        group = groups[priority]
        ceiling = _group_ceiling(group, excess)
        for field in group:
            size = field.size()
            body = field.holder[field.key]
            if size <= ceiling or len(body) <= field.minimum:
                continue
            field.holder[field.key] = _excerpt(body, ceiling, field.minimum, _RULE)
            changed[field.message_id] = None
            excess -= size - field.size()
            if excess <= 0:
                return list(changed)
    return list(changed)


def _context(history: list[dict], remaining: int) -> list[dict]:
    """Use only spare budget. The closest earlier proposal takes precedence."""
    prior = []
    for row in reversed(history):
        size = _json_size(row) + int(bool(prior))
        if size > remaining:
            candidate = {k: v for k, v in row.items() if k != "attachments"}
            field = _InputText(row["id"], candidate, "content")
            available = remaining - (_json_size(candidate) - field.size()) - int(bool(prior))
            if available >= min(field.minimum, len(candidate["content"])) and candidate["content"]:
                field.clip(available)
                if _json_size(candidate) + int(bool(prior)) <= remaining:
                    prior.append(candidate)
            break
        prior.append(row)
        remaining -= size
    return prior[::-1]


def plan(kind: str, messages: list[dict], previous: list[dict], budget: int) -> list[ReadingWindow]:
    """Pack whole turns from the latest decision back to its supporting context."""
    if kind != "decision":
        raise ValueError(kind)
    limit = max(256, 2 * budget)
    empty = _json_size([[], []])
    groups = []
    group = []
    size = empty
    for turn in reversed(reading_turns(messages)):
        unit = _json_size(turn) - 2
        if group and size + 1 + unit > limit:
            groups.append(group)
            group = []
            size = empty
        size += int(bool(group)) + unit
        group.append(turn)
    if group:
        groups.append(group)
    history = list(chain.from_iterable(reading_turns(previous)))
    windows = []
    for group in reversed(groups):
        rows = list(chain.from_iterable(reversed(group)))
        clipped = _clip(rows, limit)
        prior = _context(history, limit - _json_size([[], rows]))
        windows.append(ReadingWindow(rows, prior, clipped))
        history = rows
    return windows
