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
    _drop_group,
    _group_ceiling,
    _InputText,
    _json_size,
    _member_excerpt,
    _turn_order,
    jsonable,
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
            turns.append((_turn_order(source), rows))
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
_RESULT = re.compile(
    r"已(?:经|完成|提交|上线|合并|发布|修复|恢复|暂停|撤回|交付|部署|通过)|阻塞|失败|尚未|未通过|"
    r"\b(?:completed|submitted|merged|deployed|published|failed|blocked|paused|resumed|reverted|fixed)\b",
    re.I,
)
_QUALIFIER = re.compile(
    r"仅在|仅限|尚未|仍用|除外|不变|不包括|未发布|\b(?:only|unless|except|unchanged|not yet)\b",
    re.I,
)
_SENTENCE = re.compile(r"(?<=[。！？!?])|(?<=\.)(?=\s)")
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
        offset += len(line)
        # A Markdown bullet can start with the same marker as a patch line.
        bullet = line.lstrip().startswith(("- ", "+ ")) and (
            signal.search(line) or _QUALIFIER.search(line)
        )
        if fenced or (_ARTIFACT.match(line) and not bullet):
            rank = 2 if reference else 0
        elif line.strip().startswith(("```", "~~~")) or not line.strip():
            rank = 2 if reference else 1
        else:
            rank = 1
            for sentence in _SENTENCE.split(line):
                if not sentence.strip():
                    if sentence:
                        lines.append((rank, sentence))
                    continue
                reference = bool(_REFERENCE.search(sentence))
                rank = (
                    2 if reference or signal.search(sentence) or _QUALIFIER.search(sentence) else 1
                )
                lines.append((rank, sentence))
            continue
        lines.append((rank, line))
    return [
        (rank, "".join(line for _, line in group))
        for rank, group in groupby(lines, key=lambda v: v[0])
    ]


def _excerpt(
    text: str, target: int, floor: int, signal: re.Pattern, *, artifacts_only: bool = False
) -> str:
    """Spend the cut on artifacts, then ordinary paragraphs, before evidence."""
    parts = _parts(text, signal)
    sizes = [_json_size(part) - 2 for _, part in parts]
    excess = sum(sizes) - target
    remaining = len(text) - floor
    for index in sorted(range(len(parts)), key=lambda i: (parts[i][0], -sizes[i])):
        if excess <= 0 or remaining <= 0:
            break
        rank, body = parts[index]
        if artifacts_only and rank:
            break
        minimum = max(len(_OMITTED) + 2, len(body) - remaining)
        if minimum >= len(body):
            continue
        shortened = _member_excerpt(body, max(minimum, sizes[index] - excess), minimum)
        parts[index] = (rank, shortened)
        excess -= sizes[index] - (_json_size(shortened) - 2)
        remaining -= len(body) - len(shortened)
    result = "".join(value for _, value in parts)
    # Many tiny alternating blocks can cost more in omission markers than they save.
    return (
        _member_excerpt(text, target, floor)
        if not artifacts_only and excess > 0 and remaining > 0
        else result
    )


def _clip(rows: list[dict], limit: int, kind: str) -> list[str]:
    excess = _json_size([[], rows]) - limit
    if excess <= 0:
        return []
    groups: dict[int, list[_InputText]] = {}
    signal = _RULE if kind == "decision" else _RESULT
    seen = set()
    optional_files = []
    for row in rows:
        text = row["content"]
        member = row["role"] in _ROLE_MEMBER
        priority = (3 if kind == "decision" else 2) if member else 1
        if signal.search(text):
            priority = 3 if kind == "timeline" and text in seen else 4
        seen.add(text)
        groups.setdefault(priority, []).append(_InputText(row["id"], row, "content"))
        if row.get("attachments") and text.strip() and not _REFERENCE.search(text):
            optional_files.append(row)
        for item in row.get("attachments", []):
            rank = 4 if not text.strip() or _REFERENCE.search(text) else 0
            groups.setdefault(rank, []).append(_InputText(row["id"], item, "text"))
    changed = {}
    # Discard large logs even inside a result report before shortening other evidence.
    # For an explicitly referenced file the data itself can be the whole rule.
    bodies = (f for f in chain.from_iterable(groups.values()) if f.key == "content")
    for field in sorted(bodies, key=lambda f: -f.size()):
        size = field.size()
        body = field.holder[field.key]
        if len(body) <= field.minimum:
            continue
        result = _excerpt(body, size - excess, field.minimum, signal, artifacts_only=True)
        if result != body:
            field.original = body
            field.holder[field.key] = result
            changed[field.message_id] = None
            excess -= size - field.size()
            if excess <= 0:
                return list(changed)
    for priority in sorted(groups):
        group = groups[priority]
        ceiling = _group_ceiling(group, excess)
        for field in group:
            size = field.size()
            body = field.holder[field.key]
            if size <= ceiling or len(body) <= field.minimum:
                continue
            field.holder[field.key] = _excerpt(
                field.original or body, ceiling, field.minimum, signal
            )
            changed[field.message_id] = None
            excess -= size - field.size()
            if excess <= 0:
                return list(changed)
        if priority == 0:
            excess = _drop_group(optional_files, None, excess, changed)
            if excess <= 0:
                return list(changed)
    return list(changed)


def _context(history: list[dict], remaining: int, kind: str) -> list[dict]:
    """Use only spare budget. The closest earlier proposal takes precedence."""
    prior = []
    for row in reversed(history):
        size = _json_size(row) + int(bool(prior))
        if size > remaining:
            candidate = {k: v for k, v in row.items() if k != "attachments"}
            field = _InputText(row["id"], candidate, "content")
            available = remaining - (_json_size(candidate) - field.size()) - int(bool(prior))
            if available >= min(field.minimum, len(candidate["content"])) and candidate["content"]:
                if field.size() > available:
                    candidate["content"] = _excerpt(
                        candidate["content"],
                        available,
                        field.minimum,
                        _RULE if kind == "decision" else _RESULT,
                    )
                if _json_size(candidate) + int(bool(prior)) <= remaining:
                    prior.append(candidate)
            break
        prior.append(row)
        remaining -= size
    return prior[::-1]


def plan(kind: str, messages: list[dict], previous: list[dict], budget: int) -> list[ReadingWindow]:
    """Pack backward for adoptions, forward for progress. Render both in source order."""
    if kind not in ("decision", "timeline"):
        raise ValueError(kind)
    limit = max(256, 2 * budget)
    empty = _json_size([[], []])
    groups = []
    group = []
    size = empty
    direction = -1 if kind == "decision" else 1
    for turn in reading_turns(messages)[::direction]:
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
    for group in groups[::direction]:
        rows = list(chain.from_iterable(group[::direction]))
        clipped = _clip(rows, limit, kind)
        prior = _context(history, limit - _json_size([[], rows]), kind)
        windows.append(ReadingWindow(rows, prior, clipped))
        history = rows
    # Timestamps are context. Never evict evidence or change checkpoint windows for them.
    if kind == "timeline":
        times = {
            str(m["message_id"]): jsonable(m["chat_time"]) for m in messages if m.get("chat_time")
        }
        for window in windows:
            current = [
                dict(row, chat_time=times[row["id"]]) if row["id"] in times else row
                for row in window.rows
            ]
            if _json_size([window.prior, current]) <= limit:
                window.rows = current
    return windows


@dataclass
class ReadingTask:
    kind: str
    number: int
    total: int
    window: ReadingWindow
    coverage: set[int]

    @property
    def key(self) -> str:
        return self.kind if self.total == 1 else f"{self.kind}:{self.number}"

    def inputs(self, anchors: list[dict], previous_summary: str) -> dict:
        data = {"episode": self.window.rows, "prior": self.window.prior}
        if self.number == 1:
            data["previous_summary"] = previous_summary
        if self.total > 1:
            data["window"] = {"index": self.number, "total": self.total}
        if self.kind == "decision":
            visible = {row["id"] for row in self.window.rows}
            if choices := [a for a in anchors if a["message_id"] in visible]:
                data["anchors"] = choices
        return data


def schedule(
    kinds: list[str],
    windows: list[list[dict]],
    messages: list[dict],
    previous: list[dict],
    budget: int,
) -> dict[int, list[ReadingTask]]:
    """Run each task once all overlapping full windows have a chatter verdict.
    The mapping uses the original windows, before _bounded_input drops any rows.
    """
    owner = {row["id"]: i for i, rows in enumerate(windows, 1) for row in rows}
    tasks: dict[int, list[ReadingTask]] = {}
    for kind in kinds:
        if kind == "experience":
            continue
        planned = plan(kind, messages, previous, budget)
        for number, window in enumerate(planned, 1):
            coverage = {owner[row["id"]] for row in window.rows}
            tasks.setdefault(max(coverage), []).append(
                ReadingTask(kind, number, len(planned), window, coverage)
            )
    return tasks
