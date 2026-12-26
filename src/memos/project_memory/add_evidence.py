"""Rule-based evidence extracted from uploaded messages and bound resources.

Anchors follow GitHub Copilot Memory's citations: each records where a code location was
observed (source_refs), how strongly (a tool edit or write is strong, a prose mention weak) and
what would relocate it later - the line from text or tool arguments (`line_hint`), the hash of the
edited or read snippet (`snippet_sha256`) and the branch or commit seen in the conversation
(`observed_ref`). Add runs at ingestion and cannot read the repository, so every anchor is
written `validation: "unchecked"` with zero confirm / contradict counts; a reader or a later
dream checks it against the code.
"""

from __future__ import annotations

import hashlib
import json
import re

from typing import Any

from memos.project_memory._input_language import INPUT_TERMS

from .tool_observations import operation_paths, operation_status, paired_results
from .types import stable_uuid, time_key


_FILE = re.compile(
    r"(?<![\w/@])(?:[.\w@-]+/)*[.\w@-]+\.(?:py|tsx?|jsx?|mjs|cjs|go|rs|java|kt|sh|sql|"
    r"md|ya?ml|json|toml|ini|txt|csv|pdf|docx|xlsx|html|css|cpp|c|h)\b"
)
_INLINE_LINE = re.compile(r":([1-9][0-9]{0,8})(?!\w|\.[0-9])")
# A directory and an explicit line disambiguate less common file extensions.
_BODY_FILE = re.compile(
    r"(?<![\w/@])(?:[.\w@-]+/)+[.\w@-]+\.[A-Za-z0-9]+(?="
    + _INLINE_LINE.pattern
    + r")|"
    + _FILE.pattern
)
_API = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)\s+(/[\w/{}.-]+)")
_TOOL_PATH = re.compile(
    r'"(?:path|file|file_path|filepath|target_file|notebook_path)"\s*:\s*"([^"\\]+)"'
)
_SHORT_SYMBOL = re.compile(r"`([A-Za-z_]\w*)\(\)`")
_QUALIFIED_SYMBOL = re.compile(r"`([A-Za-z_]\w*(?:[.:][A-Za-z_]\w*)+)\(\)`")

# A path is only an anchor when it names a file the repository can resolve: a known code
# extension, or a directory prefix. URLs, version numbers and a bare word are prose.
_CODE_EXT = frozenset(
    [
        "py",
        "ts",
        "tsx",
        "js",
        "jsx",
        "mjs",
        "cjs",
        "go",
        "rs",
        "java",
        "kt",
        "sh",
        "sql",
        "md",
        "yaml",
        "yml",
        "json",
        "toml",
        "ini",
        "txt",
        "csv",
        "pdf",
        "docx",
        "xlsx",
        "html",
        "css",
        "cpp",
        "c",
        "h",
    ]
)
_URL = re.compile(r"(?:[A-Za-z][A-Za-z0-9+.-]*://|www\.)[^\s'\"<>()\[\]{}]*")
_DIFF_MARKS = ("diff --git ", "--- ", "+++ ")
_VERSIONISH = re.compile(r"^v?\d+(?:\.\d+)+(?:[-+][\w.]+)?$")

# Tool argument names that carry a line number, and the snippet an edit or write leaves behind
# (the new text first: it is what a later reader finds in the repository).
_LINE_ARGS = ("line", "start_line", "line_number", "lineno", "offset")
_SNIPPET_ARGS = ("new_string", "new_str", "content", "file_text", "old_string", "old_str")
# Tool argument names that carry a shell command; paths in it are observed evidence too.
_COMMAND_ARGS = ("command", "cmd", "script", "shell_command")
# A branch or commit seen in the conversation (git status, checkout and log output).
_REF = re.compile(
    r"\bOn branch (?P<branch>[\w./-]+)"
    r"|Switched to (?:a new )?branch '(?P<switched>[^']+)'"
    r"|\bcommit (?P<commit>[0-9a-f]{7,40})\b"
)
_KEY_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:[A-Za-z_][\w.-]*/[\w./-]+|[A-Z][A-Z_]+\d+|\d+(?:\.\d+)?(?:\s*(?:%|ms|kB|MB|GB|MiB|GiB))?)"
)


_UNIT = re.compile(r"^(?P<number>\d+(?:\.\d+)?)(?:\s*(?P<unit>%|ms|kB|MB|GB|MiB|GiB))?$")


def _canonical(token: str) -> str:
    """The same value written differently: ``500 ms`` and ``500ms``, ``1.0`` and ``1``."""
    number = _UNIT.match(token)
    if number is None:
        return token.rstrip(".-")
    value = number["number"]
    if "." in value:
        whole, _, fraction = value.partition(".")
        if not fraction.strip("0"):
            value = whole
    return value + (number["unit"] or "")


def key_tokens(text: str) -> set[str]:
    """Return exact values, error codes, and paths that can be checked against a witness."""
    return {_canonical(token) for token in _KEY_TOKEN.findall(text)}


def unwitnessed_tokens(text: str, witness: str, *, check_numbers: bool = True) -> set[str]:
    """Return key tokens of ``text`` that the witness does not support.

    Path-like tokens absorb sentence punctuation (``truthy/falsy.``) and the source may glue a
    prefix onto them (``non-skipped/non-todo``), so they only need to occur in the witness text.
    Numeric checks can be disabled independently of codes such as ``PG17`` and paths.
    """
    supported = key_tokens(witness)
    return {
        token
        for token in key_tokens(text)
        if (check_numbers or not _UNIT.fullmatch(token))
        and token not in supported
        and not ("/" in token and _occurs_whole(token.replace(" ", ""), witness))
    }


def _occurs_whole(token: str, witness: str) -> bool:
    # A glued prefix may only end in punctuation (``non-skipped/...``), and nothing may follow
    # that would extend the token (``api/v1`` is not witnessed by ``api/v10``, ``api/v1-beta``
    # or ``src/a.py``); sentence punctuation after it (``truthy/falsy.``) is fine.
    pattern = rf"(?<![A-Za-z0-9_]){re.escape(token)}(?![\w/]|[.-]\w)"
    return re.search(pattern, witness) is not None


def _tool_action(name: str) -> str:
    name = name.lower()
    if any(word in name for word in ("write", "patch", "edit", "replace")):
        return "modified"
    if any(word in name for word in ("read", "view", "open", "search", "grep")):
        return "viewed"
    return "mention"


def statement_key(row: dict) -> str:
    """Full statement identity shared by extraction and merge. See SQL _visible_progress."""
    return "".join(str(row.get("content") or "").split()).rstrip("。.!！")


def timeline_order(row: dict) -> tuple:
    """Order progress by report time, then source position. Old rows retain stable ties."""
    reported = time_key(row.get("time") or row.get("chat_time"))
    seq = row.get("message_seq")
    if seq is None:
        return (reported,)
    refs = row.get("source_refs") or []
    ref = refs[0] if refs else {}
    return (
        reported,
        row.get("conversation_id") or "",
        seq,
        ref.get("source_path") or "",
        ref.get("start") or 0,
    )


def message_witnesses(messages: list[dict]) -> dict[str, dict]:
    """Find each message's member witness without changing its Turn.

    A result uploaded separately may use a preceding user message in the same Episode
    when both requests came from the same caller. An assistant reply never authorizes
    a decision on its own.
    """
    members = {
        row.get("turn_id") or row["message_id"]: row
        for row in messages
        if row["role"] in ("user", "member")
    }
    witnesses = {}
    previous = None
    for row in messages:
        if row["role"] == "system":
            continue
        if row["role"] in ("user", "member"):
            previous = row
            witness = row
        else:
            witness = members.get(row.get("turn_id") or row["message_id"])
            if witness is None and previous is not None:
                caller = row.get("origin_user_id")
                if caller and caller == previous.get("origin_user_id"):
                    witness = previous
        if witness is not None:
            witnesses[str(row["message_id"])] = witness
    return witnesses


def source_ref(message_id: str, field: str, start: int, end: int) -> dict[str, Any]:
    return {"message_id": message_id, "source_path": field, "start": start, "end": end}


def text_at(message: dict[str, Any], pointer: str) -> str | None:
    """Resolve a source pointer into the original field. Offsets are Python code points."""
    if not pointer.startswith("/"):
        return None
    field: Any = message
    for part in pointer[1:].split("/"):
        token = part.replace("~1", "/").replace("~0", "~")
        if isinstance(field, dict):
            field = field.get(token)
        elif isinstance(field, list) and token.isascii() and token.isdigit() and len(token) < 9:
            index = int(token)
            field = field[index] if index < len(field) else None
        else:
            return None
    return field if isinstance(field, str) else None


OMISSION = "…[omitted]…"
# Previously checkpointed drafts can contain the original marker.
_OMISSIONS = re.compile("|".join(map(re.escape, (OMISSION, INPUT_TERMS["omission"]))))


def has_omission(quote: str) -> bool:
    return _OMISSIONS.search(quote) is not None


def omitted_spans(text: str, quote: str) -> list[tuple[int, int]]:
    """Return at most two matches. Two are enough to reject an ambiguous reference.

    Scan the two escaped literals separately to detect overlapping alternatives
    without backtracking over a long tool response. Only the marker spans a gap.
    """
    parts = _OMISSIONS.split(quote, maxsplit=2)
    if len(parts) != 2:
        return []
    left, right = (piece.strip() for piece in parts)
    if not left or not right:
        return []
    prefix, suffix = re.compile(re.escape(left)), re.compile(re.escape(right))
    first = prefix.search(text)
    if not first:
        return []
    last = suffix.search(text, first.end() + 1)
    if not last:
        return []
    spans = [(first.start(), last.end())]
    other_end = suffix.search(text, last.start() + 1)
    if other_end:
        spans.append((first.start(), other_end.end()))
    elif other_start := prefix.search(text, first.start() + 1, last.start() - 1):
        spans.append((other_start.start(), last.end()))
    return spans


def quote_ref(message: dict[str, Any], quote: Any, pointer: str = "/content") -> dict | None:
    text = text_at(message, pointer)
    if not isinstance(quote, str) or not quote.strip() or text is None:
        return None
    start = text.find(quote)
    if start >= 0:
        return source_ref(str(message["message_id"]), pointer, start, start + len(quote))
    span = _loose_span(text, quote)
    if span is None:
        return None
    return source_ref(str(message["message_id"]), pointer, *span)


# Quote marks, full-width punctuation and ellipses differ between a model's quote and the
# original without changing what the message says. Each maps to one character (or none) so
# the offsets still point into the original text.
_QUOTE_NORMALIZE = str.maketrans(
    {
        '"': "",
        "“": "",
        "”": "",
        "„": "",
        "‟": "",
        "「": "",
        "」": "",
        "『": "",
        "』": "",
        "‘": "'",
        "’": "'",
        "‚": "'",
        "‛": "'",
        "（": "(",
        "）": ")",
        "【": "[",
        "】": "]",
        "《": "<",
        "》": ">",
        "，": ",",
        "。": ".",
        "、": ",",
        "：": ":",
        "；": ";",
        "！": "!",
        "？": "?",
        "－": "-",
        "–": "-",
        "—": "-",
        "～": "~",
        "　": " ",
        "…": "",
        "⋯": "",
        "·": "",
    }
)


def _cjk(char: str) -> bool:
    return "\u4e00" <= char <= "\u9fff"


def _glued(left: str, right: str) -> bool:
    """Two characters a space may sit between without changing the value: ``500 ms`` or adjacent Chinese characters."""
    if left.isdigit() and right.isalpha():
        return True  # a number and its unit
    return _cjk(left) or _cjk(right)  # Chinese text spaces its terms freely


def _string_leaves(value: object, pointer: str) -> list[tuple[str, str]]:
    if isinstance(value, str):
        return [(pointer, value)]
    if isinstance(value, dict):
        return [
            leaf
            for key, item in value.items()
            for leaf in _string_leaves(
                item, f"{pointer}/{str(key).replace('~', '~0').replace('/', '~1')}"
            )
        ]
    if isinstance(value, list):
        return [
            leaf
            for index, item in enumerate(value)
            for leaf in _string_leaves(item, f"{pointer}/{index}")
        ]
    return []


def field_texts(message: dict[str, Any], hint: str | None = None) -> list[tuple[str, str]]:
    """Where a draft's quote may really live: the body, the parsed attachments, tool arguments.

    A model often puts a file name into `source_path` ("/content/report.ts", an absolute path);
    that is a location hint, not a field, so the caller tries it and then every real field.
    """
    fields: list[tuple[str, str]] = []
    for pointer in (hint, "/content"):
        if pointer and (text := text_at(message, pointer)) is not None:
            fields.append((pointer, text))
    for index, item in enumerate(message.get("attachments") or []):
        if isinstance(item, dict) and item.get("status") == "done":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                fields.append((f"/attachments/{index}/text", text))
    fields.extend(_string_leaves(message.get("tool_calls") or [], "/tool_calls"))
    seen: set[str] = set()
    return [
        (pointer, text) for pointer, text in fields if not (pointer in seen or seen.add(pointer))
    ]


def resolve_quote(
    message: dict[str, Any], quote: Any, hint: Any | None = None, *, clipped: bool = False
) -> tuple[str, dict] | None:
    """The field a quote really lives in, with its ref, or None when no field contains it."""
    if clipped and isinstance(quote, str) and has_omission(quote):
        pointer = hint or "/content"
        text = text_at(message, pointer)
        if text is None:
            return None
        if quote in text:
            return pointer, quote_ref(message, quote, pointer)
        spans = omitted_spans(text, quote)
        if len(spans) != 1:
            return None
        return pointer, source_ref(str(message["message_id"]), pointer, *spans[0])
    for pointer, _text in field_texts(message, hint if isinstance(hint, str) else None):
        if (ref := quote_ref(message, quote, pointer)) is not None:
            return pointer, ref
    return None


def _squash(text: str) -> tuple[str, list[int]]:
    """Collapse whitespace runs and unify quotes and punctuation, keeping each offset."""
    chars: list[str] = []
    offsets: list[int] = []
    pending = False
    for index, char in enumerate(text):
        char = char.translate(_QUOTE_NORMALIZE)
        if not char:
            continue
        if char.isspace():
            pending = bool(chars)
            continue
        if pending and not _glued(chars[-1] if chars else "", char):
            chars.append(" ")
            offsets.append(index - 1)
        pending = False
        lowered = char.lower()
        chars.append(lowered if len(lowered) == 1 else char)
        offsets.append(index)
    return "".join(chars), offsets


def _loose_span(text: str, quote: str) -> tuple[int, int] | None:
    """Find a quote that differs from the original only in layout and punctuation."""
    flat, offsets = _squash(text)
    needle, _ = _squash(quote)
    if not needle:
        return None
    position = flat.find(needle)
    if position < 0 or flat.find(needle, position + 1) >= 0:
        return None  # Absent or ambiguous: never guess which occurrence was meant.
    return offsets[position], offsets[position + len(needle) - 1] + 1


def _observation(
    message: dict[str, Any], pointer: str, match: re.Match, group: int, kind: str, action: str
) -> dict:
    ref = source_ref(str(message["message_id"]), pointer, *match.span(group))
    value = match[group]
    path = value.removeprefix("./") if kind in ("file", "test") else None
    return {
        "observation_id": stable_uuid(
            f"anchor-observation:{message.get('conversation_key')}:{ref}:{kind}"
        ),
        "snapshot_id": str(message["message_id"]),
        "kind": kind,
        "path": path,
        "qualified_name": value if kind == "symbol" else None,
        "http_method": match[1] if kind == "api" else None,
        "route": value if kind == "api" else None,
        "source_refs": [ref],
        "quote": value,
        "change_kind": action,
        "strength": "weak" if action == "mention" else "strong",
        "status": "unresolved",
        "trust": "inferred",
        "evidence": "tool_arguments" if pointer != "/content" else "message_text",
        "line_hint": None,
        "snippet_sha256": None,
        "observed_ref": None,
        "validation": "unchecked",
        "checked_at": None,
        "confirm_count": 0,
        "contradict_count": 0,
        "task_id": message.get("origin_task_id") or message.get("task_id"),
    }


def _arguments(raw: str) -> dict[str, Any]:
    try:
        value = json.loads(raw)
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _line_hint(arguments: dict[str, Any]) -> int | None:
    for name in _LINE_ARGS:
        value = arguments.get(name)
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
    return None


def _snippet_sha256(arguments: dict[str, Any]) -> str | None:
    for name in _SNIPPET_ARGS:
        value = arguments.get(name)
        if isinstance(value, str) and value:
            return hashlib.sha256(value.encode("utf-8")).hexdigest()
    return None


def _observed_refs(messages: list[dict]) -> list[str | None]:
    """For each message, the latest branch or commit seen at or before it, else the first one
    seen after it (None when the conversation shows none)."""
    seen: list[str | None] = []
    current = None
    for row in messages:
        for match in _REF.finditer(row.get("content") or ""):
            branch = match["branch"] or match["switched"]
            current = f"branch:{branch}" if branch else f"commit:{match['commit']}"
        seen.append(current)
    first = next((ref for ref in seen if ref), None)
    return [ref or first for ref in seen]


def _spans(pattern: re.Pattern, text: str) -> list[tuple[int, int]]:
    return [match.span() for match in pattern.finditer(text)]


def _inside(position: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in spans)


def _on_diff_header(text: str, start: int) -> bool:
    """The match sits inside a diff header (``diff --git a/x b/x``, ``--- a/x``, ``+++ b/x``),
    possibly behind a line number from ``grep -n`` / ``nl`` output."""
    lead = text[text.rfind("\n", 0, start) + 1 : start]
    return any(mark in lead for mark in _DIFF_MARKS)


def anchor_path(text: str, start: int, value: str, *, urls: list[tuple[int, int]]) -> str | None:
    """The path worth an anchor, or None when the match is a URL, a version, diff noise.

    A body of prose contains shapes that look like paths but are not: a documentation URL,
    a version number, and the ``a/`` / ``b/`` sides of a ``diff --git`` header. None of them
    names a file the repository can resolve, so none of them may become an anchor.
    """
    if _inside(start, urls):
        return None
    path = value.strip().strip("`'\" ,;:()[]<>")
    if not path or _VERSIONISH.match(path):
        return None
    if path[:2] in ("a/", "b/") and _on_diff_header(text, start):
        path = path[2:]
    path = path.removeprefix("./")
    if not path or _VERSIONISH.match(path):
        return None
    name = path.rsplit("/", 1)[-1]
    extension = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    if extension not in _CODE_EXT and "/" not in path:
        return None
    return path


def collect_anchors(messages: list[dict], bindings: list[dict] | None = None) -> list[dict]:
    """Record observations with exact source pointers and trusted explicit bindings."""
    observations: list[dict] = []
    results = paired_results(messages)
    refs = _observed_refs(messages)
    for position, row in enumerate(messages):
        found = len(observations)
        body = row.get("content") or ""
        urls = _spans(_URL, body)
        for match in _BODY_FILE.finditer(body):
            path = anchor_path(body, match.start(), match[0], urls=urls)
            if path is None:
                continue
            observation = _observation(row, "/content", match, 0, "file", "mention")
            observation["path"] = path
            # A written location is only a hint. Keep the exact path span and trust unchanged.
            if line := _INLINE_LINE.match(body, match.end()):
                observation["line_hint"] = int(line[1])
            observations.append(observation)
        # A top-level function has no class qualifier. Only a single file location
        # on its own line can scope it. Never give the symbol the file’s verification.
        if found < len(observations) and "`" in body:
            files = iter(observations[found:])
            location = next(files, None)
            for line in re.finditer(r"[^\r\n]+", body):
                on_line = []
                while location and location["source_refs"][0]["start"] < line.end():
                    on_line.append(location)
                    location = next(files, None)
                if len(on_line) == 1 and on_line[0]["line_hint"]:
                    for short in _SHORT_SYMBOL.finditer(body, line.start(), line.end()):
                        symbol = _observation(row, "/content", short, 1, "symbol", "mention")
                        symbol["path"] = on_line[0]["path"]
                        observations.append(symbol)
                if location is None:
                    break
        for match in _API.finditer(body):
            observations.append(_observation(row, "/content", match, 2, "api", "mention"))
        for match in _QUALIFIED_SYMBOL.finditer(body):
            observations.append(_observation(row, "/content", match, 1, "symbol", "mention"))
        for index, call in enumerate(row.get("tool_calls") or []):
            function = call.get("function") or {}
            arguments = function.get("arguments")
            if not isinstance(arguments, str):
                continue
            name = str(function.get("name") or "")
            pointer = f"/tool_calls/{index}/function/arguments"
            parsed = _arguments(arguments)
            hints = {"line_hint": _line_hint(parsed), "snippet_sha256": _snippet_sha256(parsed)}
            reply = results.get((position, index))
            status = operation_status(reply)
            hints["operation_status"] = status
            if reply:
                hints["result_message_id"] = reply["message_id"]
            arg_urls = _spans(_URL, arguments)
            action = _tool_action(name) if status == "success" else "mention"
            for match in _TOOL_PATH.finditer(arguments):
                path = anchor_path(arguments, match.start(1), match[1], urls=arg_urls)
                if path is None:
                    continue
                kind = "test" if path.startswith(("test/", "tests/")) else "file"
                observation = _observation(row, pointer, match, 1, kind, action)
                observation["path"] = path
                observations.append({**observation, **hints})
            # A path a shell command names is observed evidence too (git diff -- src/cache.py).
            commands = [
                value
                for key, value in parsed.items()
                if key in _COMMAND_ARGS and isinstance(value, str)
            ]
            seen = {match[1] for match in _TOOL_PATH.finditer(arguments)}
            for value, intent in operation_paths(name, parsed).items():
                if not value or value in seen:
                    continue
                match = re.search(re.escape(value), arguments)
                if match is None:
                    continue
                path = anchor_path(arguments, match.start(), value, urls=arg_urls)
                if not path:
                    continue
                seen.add(value)
                kind = "test" if path.startswith(("test/", "tests/")) else "file"
                observation = _observation(
                    row, pointer, match, 0, kind, intent if status == "success" else "mention"
                )
                observations.append({**observation, **hints})
            for match in _FILE.finditer(arguments):
                text = match[0]
                if (
                    text in seen
                    or any(path.endswith(("/" + text, " " + text)) for path in seen)
                    or not any(text in command for command in commands)
                ):
                    continue
                seen.add(text)
                path = anchor_path(arguments, match.start(), text, urls=arg_urls)
                if path is None:
                    continue
                kind = "test" if path.startswith(("test/", "tests/")) else "file"
                observation = _observation(row, pointer, match, 0, kind, action)
                observation["path"] = path
                observations.append({**observation, **hints})
        for observation in observations[found:]:
            observation["observed_ref"] = refs[position]

    # Bindings are supplied by the scoped Space, never by an uploaded message or the model.
    for observation in observations:
        path = observation["path"]
        matches = [
            (binding["binding_id"], binding["paths"][path])
            for binding in bindings or []
            if binding.get("binding_id") and path and (binding.get("paths") or {}).get(path)
        ]
        if len(matches) == 1 and observation["qualified_name"]:
            observation["binding_id"] = matches[0][0]
        elif len(matches) == 1:
            observation["binding_id"], observation["anchor_id"] = matches[0]
            observation.update(status="resolved", trust="verified")
        elif matches:
            observation["status"] = "ambiguous"
        # The Topic merges anchors by this key: the first of the sorted candidate keys.
        observation["key"] = next(iter(anchor_keys([observation])), None)
    return observations


def anchor_keys(anchors: list[dict]) -> list[str]:
    keys = set()
    for anchor in anchors:
        binding = f"{anchor['binding_id']}:" if anchor.get("binding_id") else ""
        if anchor.get("qualified_name"):
            prefix = f"{anchor['path']}#" if anchor.get("path") else ""
            keys.add(f"symbol:{binding}{prefix}{anchor['qualified_name']}")
        elif anchor.get("path"):
            keys.add(f"path:{binding}{anchor['path']}")
        if anchor.get("route"):
            keys.add(f"api:{anchor['http_method']}:{anchor['route']}")
        if anchor.get("status") == "resolved" and anchor.get("trust") == "verified":
            keys.add(f"anchor:{anchor['binding_id']}:{anchor['anchor_id']}")
    return sorted(keys)


def strong_anchor_keys(anchors: list[dict]) -> set[str]:
    """Keep operational evidence apart from simple textual mentions."""
    return set(
        anchor_keys(
            [
                anchor
                for anchor in anchors
                if anchor.get("operation_status") not in ("unknown", "failed")
                and (
                    anchor.get("strength") == "strong"
                    or anchor.get("change_kind")
                    in ("viewed", "created", "modified", "renamed", "deleted", "moved")
                    or (anchor.get("status") == "resolved" and anchor.get("trust") == "verified")
                )
            ]
        )
    )
