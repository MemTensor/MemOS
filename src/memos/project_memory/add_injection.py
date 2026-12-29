"""Remove recalled context before Project Add creates rows from a trajectory."""

from __future__ import annotations

import json
import re

from typing import Any

from memos.project_memory._input_language import INPUT_PATTERNS, INPUT_TERMS


_MEMORY_TOOLS = {
    "memory_search",
    "memos_search",
    "search_memory",
    "search_memories",
    "search_project_memory",
    "project_memory_search",
    "search_team_memory",
    "team_memory_search",
    "memory_recall",
    "recall_memory",
    "memory_get",
}
_RESULT_FIELDS = {"decisions", "experiences", "timelines", "episodes", "messages", "topics"}
_TAG = re.compile(
    r"(?:<|(?<!\\)\\+u003c)(?P<close>\\*/)?(?P<name>memos_context|project_index|team_memory)"
    r"(?=[\s>\\])[^<>]*?(?:>|(?<!\\)\\+u003e)",
    re.IGNORECASE,
)
# An unmatched opening tag alone may be a literal in a discussion or source code.
_INTRO = re.compile(
    r"Before you start, here is what the team's shared memory returned for this task "
    r"\(retrieved automatically from earlier sessions of team members; it can be incomplete, "
    r"and not everything in it need apply to you\):(?:\s|\\+[rn])*$"
)
_RESULT_START = re.compile(
    r"(?:\s|\\+[rn])*(?:Decision status guide\b|(?:decisions|experiences|timelines|episodes|messages|topics):\s*[\[{])",
    re.IGNORECASE,
)
_BOUNDARY = re.compile(INPUT_PATTERNS["transcript_boundary"])
# A grep hit on the opening of a rollout input can consist entirely of metadata
# and a clipped injected prefix. Do not keep the filename as a new memory.
_ROLLOUT = re.compile(INPUT_PATTERNS["rollout_output"])


def is_memory_tool(name: Any) -> bool:
    """Match declared tool names, including MCP-qualified ones, never command text."""
    if not isinstance(name, str):
        return False
    name = name.casefold()
    if name.startswith("mcp__"):
        name = name.rsplit("__", 1)[-1]
    return name in _MEMORY_TOOLS


def _strip_blocks(text: str, output: bool) -> str:
    stacks: dict[str, list[tuple[int, int, bool]]] = {}
    spans = []
    for match in _TAG.finditer(text):
        name = match["name"].lower()
        stack = stacks.setdefault(name, [])
        if match["close"]:
            if stack:
                spans.append((stack.pop()[0], match.end()))
            continue
        start = match.start()
        intro = None
        if name == "team_memory":
            intro = _INTRO.search(text, max(0, start - 320), start)
        stack.append((intro.start() if intro else start, match.end(), bool(intro)))

    # A single message can quote several independent clipped records. Never
    # consume the next task paragraph or command output along with a partial tag.
    boundaries = _BOUNDARY.finditer(text)
    boundary = None
    covered = 0
    for start, body, has_intro in stacks.get("team_memory", []):
        if start < covered:
            continue
        if boundary is None or boundary.start() < body:
            boundary = next((m for m in boundaries if m.start() >= body), None)
        clipped = boundary is not None and boundary.lastgroup == "clip"
        clipped_block = (
            output
            and clipped
            and text.startswith(("\n", "\r\n", r"\n"), body)
            and (start == 0 or text[start - 1] == "\n")
        )
        if not (has_intro or _RESULT_START.match(text, body) or clipped_block):
            continue
        end = boundary.start() if boundary else len(text)
        # A grep line containing escaped JSON ends at the next physical newline.
        newline = text.find("\n", body, end) if output and text.startswith("\\", body) else -1
        if newline >= 0:
            end = newline
        elif clipped:
            end = boundary.end()
            if output and has_intro and _ROLLOUT.fullmatch(text, 0, start):
                start = 0
        spans.append((start, end))
        covered = end

    if not spans:
        return text
    pieces = []
    end = 0
    for start, stop in sorted(spans):
        if start >= end:
            pieces.append(text[end:start])
        end = max(end, stop)
    pieces.append(text[end:])
    return "".join(pieces)


def _clean_json(value: Any, output: bool, depth: int) -> Any:
    """Restrict unclosed markers to their own JSON string, even in encoded payloads."""
    if isinstance(value, str):
        return strip_injection(value, output=output, depth=depth)
    if isinstance(value, list):
        return [_clean_json(v, output, depth) for v in value]
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if (
                output
                and key == "project_mem"
                and isinstance(item, dict)
                and any(isinstance(item.get(k), list) for k in _RESULT_FIELDS)
            ):
                continue
            result[key] = _clean_json(item, output, depth)
        return result
    return value


def strip_injection(text: str, *, output: bool = False, depth: int = 0) -> str:
    """Keep unmarked inputs byte-for-byte, including normal tool replies and arguments."""
    lowered = text.lower()
    if not any(
        tag in lowered for tag in ("memos_context", "project_index", "team_memory")
    ) and not (output and "project_mem" in lowered):
        return text
    # A transcript can wrap a complete JSON reply in a terminal header and exit code.
    prefix, payload, suffix = "", text, ""
    if output and text.startswith(INPUT_TERMS["output_marker"] + "\n"):
        prefix = INPUT_TERMS["output_marker"] + "\n"
        payload, footer, rest = text[len(prefix) :].partition("\n" + INPUT_TERMS["exit_marker"])
        suffix = footer + rest
    if depth < 4 and payload.lstrip().startswith(("{", "[", '"')):
        try:
            value = json.loads(payload)
            cleaned = _clean_json(value, output, depth + 1)
            if value == cleaned:
                return text
            return prefix + json.dumps(cleaned, ensure_ascii=False, separators=(",", ":")) + suffix
        except (ValueError, RecursionError):
            # Terminal output and clipped JSON records are often incomplete.
            pass
    return _strip_blocks(text, output)
