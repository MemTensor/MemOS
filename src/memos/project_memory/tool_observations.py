"""Static file-operation evidence. Never execute an uploaded command."""

from __future__ import annotations

import json
import re
import shlex

from collections import defaultdict


def paired_results(messages: list[dict]) -> dict[tuple[int, int], dict]:
    """Reject ambiguous IDs, cross-agent replies and replies preceding a call."""
    calls = defaultdict(list)
    results = defaultdict(list)
    for i, row in enumerate(messages):
        scope = (row.get("project_id"), row.get("conversation_key"), row.get("agent_id"))
        if row.get("role") == "assistant":
            for j, call in enumerate(row.get("tool_calls") or []):
                if cid := call.get("id"):
                    calls[(*scope, cid)].append((i, j))
        if row.get("role") == "tool" and row.get("tool_call_id"):
            results[(*scope, row["tool_call_id"])].append(i)
    return {
        positions[0]: messages[results[key][0]]
        for key, positions in calls.items()
        if len(positions) == len(results[key]) == 1 and positions[0][0] < results[key][0]
    }


def operation_status(reply: dict | None) -> str:
    if not reply:
        return "unknown"
    text = (reply.get("content") or "").strip()
    try:
        payload = json.loads(text)
    except ValueError:
        payload = None
    data = payload if isinstance(payload, dict) else {}
    flags = []
    for item in (reply, data):
        for name in ("exit_code", "returncode", "exitCode"):
            if name in item:
                flags.append(str(item[name]) == "0")
        for key in ("success", "ok", "is_error"):
            if type(item.get(key)) is bool:
                flags.append(item[key] != (key == "is_error"))
        if item.get("error") or item.get("errors") or item.get("partial"):
            return "failed"
        status = str(item.get("status", "")).lower()
        if status:
            flags.append(status in ("success", "succeeded", "ok", "completed", "done"))
    if data:
        text = str(data.get("message", ""))
    if re.search(r"(?i)\b(error|failed|failure|partial|denied|unsuccessful|not found)\b", text):
        return "failed"
    for code in re.findall(r"(?im)^(?:process exited with code|exit code:?)\s*(-?\d+)\b", text):
        flags.append(int(code) == 0)
    if flags:
        return "success" if all(flags) else "failed"
    if re.match(r"(?i)^(?:ok|success|successfully|done|applied patch)\b", text):
        return "success"
    return "unknown"


_HEADERS = {
    "Add File": "created",
    "Delete File": "deleted",
    "Update File": "modified",
    "Move to": "moved",
}


def operation_paths(name: str, args: dict) -> dict[str, str]:
    """Recognize patch headers or a single simple command with literal paths."""
    paths = {}
    if name.lower().endswith("apply_patch"):
        for key in ("patch", "input", "patch_text"):
            patch = args.get(key)
            if isinstance(patch, str):
                for op, path in re.findall(
                    r"(?m)^\*\*\* (Add File|Delete File|Update File|Move to): ([^\r\n]+)", patch
                ):
                    paths[path.strip()] = _HEADERS[op]
    if name.lower() not in ("exec_command", "shell", "bash", "run_command", "terminal"):
        return paths
    command = args.get("cmd") or args.get("command")
    if not isinstance(command, str) or any(c in command for c in ";&|$\n`"):
        return paths
    try:
        parser = shlex.shlex(command, posix=True, punctuation_chars="<>")
        parser.whitespace_split = True
        words = list(parser)
    except ValueError:
        return paths
    if not words:
        return paths
    read = words[0].split("/")[-1] in ("cat", "head", "tail", "less", "more")
    redirect = None
    for part in words[1:]:
        if part in (">", ">>", "<"):
            redirect = "viewed" if part == "<" else "modified"
        elif redirect:
            paths[part] = redirect
            redirect = None
        elif read and not part.startswith("-"):
            paths[part] = "viewed"
    return paths
