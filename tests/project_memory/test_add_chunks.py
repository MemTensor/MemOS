"""Pure unit tests of the chunk rules that split one message into its rows (Add 04).

A message never merges with its neighbours: the rows of a field only cover that field.
"""

from __future__ import annotations

import json

from datetime import datetime, timedelta, timezone
from itertools import pairwise

import pytest

from memos.configs.project_memory_limits import load_limits
from memos.project_dbs.message_rows import join_field
from memos.project_memory.add_chunks import ChunkSettings
from memos.project_memory.add_rows import message_rows, rows_of_messages


T0 = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)


def words(text: str) -> int:
    """A predictable token count for the tests: whitespace-separated words."""
    return len(text.split())


SMALL = ChunkSettings(
    dialog_tokens=20,
    split_tokens=40,
    overlap_percent=12,
    tool_tokens=30,
    code_chars=200,
    section_min_tokens=10,
    section_max_tokens=25,
)


def msg(seq, role, content="", *, turn=1, tool_calls=None, attachments=None, chat_time=None):
    return {
        "project_id": "p",
        "conversation_key": "c",
        "message_id": f"m{seq}",
        "message_seq": seq,
        "turn_seq": turn,
        "role": role,
        "agent_id": None,
        "content": content,
        "tool_calls": tool_calls,
        "tool_call_id": "call" if role == "tool" else None,
        "attachments": attachments or [],
        "chat_time": chat_time or T0 + timedelta(seconds=seq),
        "accept_time": T0,
        "task_id": "t",
    }


def call(name, **arguments):
    return [{"id": "call", "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments)}}]  # fmt: skip


def run(messages, settings=SMALL):
    return rows_of_messages(messages, settings=settings, count=words)


def field(rows):
    return join_field([row.model_dump() for row in rows])


def test_adjacent_short_messages_stay_in_their_own_rows():
    messages = [
        msg(1, "system", "You are a coding agent"),
        msg(2, "user", "Raise the pool to 20 connections"),
        msg(3, "assistant", "Done, the pool now has 20 connections"),
    ]
    rows = run(messages)
    assert [(r.message_seq, r.chunk_kind, r.embed_status) for r in rows] == [
        (2, "dialog", "pending"),
        (3, "dialog", "pending"),
    ]
    assert [r.prefix for r in rows] == [
        "2026-11-19T10:00:02Z | user",
        "2026-11-19T10:00:03Z | assistant",
    ]
    assert [r.content for r in rows] == [m["content"] for m in messages[1:]]


def test_long_prose_is_split_at_paragraphs_with_overlap():
    paragraphs = [" ".join(f"p{i}w{j}" for j in range(8)) for i in range(12)]  # 96 words
    text = "\n\n".join(paragraphs)
    rows = run([msg(1, "assistant", text)])
    assert len(rows) > 3
    for before, after in pairwise(rows):
        # Consecutive windows overlap by about 12% of the window (3 of 20 words), from a word
        # start; windows end at paragraph ends.
        assert words(text[after.source_start : before.source_end]) == 3
        assert text[after.source_start - 1].isspace()
        assert text[before.source_end : before.source_end + 2] in ("\n\n", "")
        assert words(before.content) <= SMALL.dialog_tokens
    assert (rows[0].source_start, rows[-1].source_end) == (0, len(text))
    assert field(rows) == text
    # A message under the split size stays whole even above the window budget.
    (whole,) = run([msg(1, "user", " ".join(["w"] * 30))])
    assert whole.token_count == 30


def test_a_tool_reply_names_the_call_it_answers():
    messages = [
        msg(1, "user", "Run the tests"),
        msg(2, "assistant", "", tool_calls=call("bash", command="pytest -q", cwd="/repo")),
        msg(3, "tool", "3 passed"),
        msg(4, "assistant", "All green"),
    ]
    rows = run(messages)
    seqs = [r.message_seq for r in rows]
    assert seqs == [1, 2, 3, 4]  # the arguments row of the assistant is skipped, still there
    reply = rows[0]
    assert reply.content == "Run the tests" and reply.chunk_kind == "dialog"
    (tool,) = [r for r in rows if r.message_seq == 3]
    assert tool.chunk_kind == "tool" and tool.content == "3 passed"
    assert tool.tool_name == "bash" and tool.tool_call_id == "call"
    assert tool.prefix == "2026-11-19T10:00:03Z | tool | tool=bash cmd=pytest -q"
    assert rows[-1].content == "All green"


def test_tool_call_arguments_keep_their_own_skipped_row():
    messages = [msg(1, "assistant", "Checking", tool_calls=call("read", file_path="a/b.py"))]
    rows = run(messages)
    assert [(r.source_path, r.chunk_kind, r.embed_status) for r in rows] == [
        ("/content", "dialog", "pending"),
        ("/tool_calls/0/function/arguments", "tool", "skipped"),
    ]
    args = rows[1]
    assert args.tool_name == "read" and args.tool_call_id == "call"
    assert args.content == json.dumps({"file_path": "a/b.py"})
    assert args.prefix.endswith("assistant | tool=read path=a/b.py")


def test_long_tool_output_windows_embed_only_ends_and_errors():
    lines = [f"line {i} ok" for i in range(60)]  # 3 words each, 180 words
    lines[25] = "ERROR: connection refused"
    output = "\n".join(lines)
    messages = [msg(1, "assistant", tool_calls=call("bash", cmd="make test")),
                msg(2, "tool", output)]  # fmt: skip
    rows = [r for r in run(messages) if r.source_path == "/content" and r.role != "assistant"]
    assert len(rows) >= 5
    assert all(r.chunk_kind == "tool" and r.token_count <= SMALL.tool_tokens for r in rows)
    statuses = [r.embed_status for r in rows]
    error_window = next(i for i, r in enumerate(rows) if "ERROR" in r.content)
    assert statuses[0] == statuses[-1] == statuses[error_window] == "pending"
    assert {s for i, s in enumerate(statuses) if i not in (0, error_window, len(rows) - 1)} == {
        "skipped"
    }
    assert all(
        r.content.rstrip().endswith("ok") or "ERROR" in r.content for r in rows
    )  # at line ends
    assert field(rows) == output


def test_identical_tool_outputs_are_not_deduplicated():
    same = call("bash", cmd="git status")
    messages = [
        msg(1, "tool", "nothing to commit", tool_calls=same),
        msg(2, "tool", "nothing to commit\n", tool_calls=same),
        msg(3, "tool", "1 file changed", tool_calls=same),
    ]
    rows = [r for r in run(messages) if r.source_path == "/content"]
    assert [r.message_seq for r in rows] == [1, 2, 3]


DIFF = """Here is the change.
diff --git a/src/pool.py b/src/pool.py
--- a/src/pool.py
+++ b/src/pool.py
@@ -1,3 +1,3 @@
-SIZE = 10
+SIZE = 20
@@ -40,2 +40,2 @@
-TIMEOUT = 5
+TIMEOUT = 30
diff --git a/README.md b/README.md
--- a/README.md
+++ b/README.md
@@ -1 +1 @@
-Pool of 10
+Pool of 20
"""


def test_diffs_split_per_file_and_hunk_then_merge_small_pieces():
    (merged,) = run(
        [msg(1, "assistant", DIFF)], ChunkSettings(**{**vars(SMALL), "code_chars": 2000})
    )
    assert merged.chunk_kind == "code" and merged.content == DIFF
    assert "path=src/pool.py,README.md" in merged.prefix
    tight = ChunkSettings(**{**vars(SMALL), "code_chars": 80})
    rows = run([msg(1, "assistant", DIFF)], tight)
    assert len(rows) > 2 and {r.chunk_kind for r in rows} == {"code"}
    for row in rows:
        assert len("".join(row.content.split())) <= 80
        # Every piece starts at a file, a hunk or the preamble, never inside a hunk.
        assert row.content.startswith(("Here is", "diff --git", "@@"))
    assert field(rows) == DIFF


def test_fenced_code_blocks_stay_whole_and_are_code_rows():
    block = "```python\ndef size():\n    return 20\n```"
    text = f"Use this helper:\n\n{block}\n\nThen restart."
    (row,) = run([msg(1, "assistant", text)])
    assert row.chunk_kind == "code" and block in row.content
    tight = ChunkSettings(**{**vars(SMALL), "code_chars": 30})
    rows = run([msg(1, "assistant", text)], tight)
    assert any(r.content.strip() == block for r in rows)  # the block is never cut
    assert field(rows) == text


MARKDOWN = (
    """# Design
Intro words here.

## Queue
"""
    + " ".join(["queue"] * 20)
    + """

| a | b |
|---|---|
| 1 | 2 |

## Storage
```sql
SELECT 1;
```
Short note.
"""
)


def test_attachment_markdown_splits_by_headings_and_keeps_tables_and_code():
    attachment = {
        "part_index": 1,
        "type": "file",
        "filename": "design.md",
        "status": "done",
        "text": MARKDOWN,
    }
    image = {"part_index": 3, "type": "image", "status": "done", "url": "https://cdn/x.png",
             "text": "A chart.\n\nIt shows p95 at 120 ms."}  # fmt: skip
    pending = {"part_index": 2, "type": "image", "status": "pending", "url": "https://cdn/y.png"}
    message = msg(3, "user", "See attached", attachments=[attachment, pending, image])
    rows = [r for r in message_rows(message, settings=SMALL, count=words) if r.source_path
            != "/content"]  # fmt: skip
    assert {r.chunk_kind for r in rows} == {"attachment"}
    paths = [r.source_path for r in rows]
    assert set(paths) == {"/attachments/0/text", "/attachments/1/text", "/attachments/2/text"}
    files = [r for r in rows if r.source_path == "/attachments/0/text"]
    assert any("| 1 | 2 |" in r.content and "|---|---|" in r.content for r in files)
    assert any("```sql\nSELECT 1;\n```" in r.content for r in files)
    assert files[0].prefix == "2026-11-19T10:00:03Z | user | design.md | Design"
    assert any(r.prefix.endswith("design.md | Design > Queue") for r in files)
    assert field(files) == MARKDOWN
    (placeholder,) = [r for r in rows if r.source_path == "/attachments/1/text"]
    assert (placeholder.content, placeholder.embed_status) == ("", "skipped")
    assert placeholder.attachment.status == "pending"
    (picture,) = [r for r in rows if r.source_path == "/attachments/2/text"]
    assert picture.content == image["text"]  # one row per image description


def test_inline_file_text_is_cut_on_arrival_and_never_crosses_the_message():
    attachment = {
        "part_index": 1,
        "type": "file",
        "status": "done",
        "text": "Short spec.",
        "filename": "s.txt",
    }
    rows = run([msg(5, "user", "Spec attached", attachments=[attachment]),
                msg(6, "assistant", "Read it")])  # fmt: skip
    assert [(r.message_seq, r.chunk_kind) for r in rows] == [
        (5, "dialog"),
        (5, "attachment"),
        (6, "dialog"),
    ]
    assert rows[1].message_seq == 5 and rows[1].content == "Short spec."


def test_chunk_sizes_come_from_project_memory_limits():
    settings = ChunkSettings.from_limits(load_limits({}))
    assert settings == ChunkSettings()
    assert (settings.dialog_tokens, settings.split_tokens, settings.overlap_percent) == (
        1024,
        2048,
        12,
    )
    assert (settings.tool_tokens, settings.code_chars) == (2048, 2000)
    assert (settings.section_min_tokens, settings.section_max_tokens) == (512, 1024)
    tuned = load_limits({"PROJECT_MEMORY_LIMIT_CHUNK_DIALOG_TOKENS": "512"})
    assert ChunkSettings.from_limits(tuned).dialog_tokens == 512
    with pytest.raises(ValueError):
        load_limits({"PROJECT_MEMORY_LIMIT_CHUNK_OVERLAP_PERCENT": "100"})


@pytest.mark.parametrize(
    "text",
    [
        "progress ok\n" * 5120,
        "\n" * 12000 + "中文日志" * 5000 + "\t" * 13000,
        json.dumps({"path": "abc123缺少" * 7000}, ensure_ascii=False),
        " x" * 10240 + "\n" * 9000,
    ],
    ids=["lines", "whitespace", "json", "tail"],
)
def test_tools_count_final_slices_and_keep_whitespace(text):
    rows = message_rows(msg(1, "tool", text))
    assert field(rows) == text
    assert all(r.token_count <= 2048 for r in rows)
    assert all(a.source_end == b.source_start for a, b in pairwise(rows))


def test_tool_error_reaches_embedding_with_prefix():
    from memos.project_memory.add_vectors import _row_text

    error = "ERROR: connection refused"
    for text in (
        "progress ok\n" * 2900 + error + "\nprogress ok" * 2219,
        "a" * 7950 + " " + error + " " + "a" * 20000,
    ):
        messages = [
            msg(1, "assistant", tool_calls=call("bash", cmd="x" * 200)),
            msg(2, "tool", text),
        ]
        rows = [r for r in rows_of_messages(messages) if r.role == "tool"]
        assert field(rows) == text
        assert any(error in _row_text(r) and r.embed_status == "pending" for r in rows)
        assert all(_row_text(r).endswith(r.content) for r in rows)


@pytest.mark.parametrize(
    "text",
    [
        "alpha\n\nbeta\n\n" * 900,
        "a" * 9500 + " FINAL_APPROVAL",
        "a" * 9000 + "中文变更" * 1200,
        " " * 10000 + "approved" + "\n" * 14000,
    ],
    ids=["paragraph-cost", "vector-tail", "mixed-density", "padding"],
)
def test_dialogue_checks_final_budget_and_embedding(text):
    from memos.project_memory.add_vectors import _row_text

    rows = message_rows(msg(1, "user", text))
    assert field(rows) == text
    assert all(row.chunk_kind == "dialog" for row in rows)
    assert all(_row_text(r) == r.prefix + "\n" + r.content for r in rows)
    assert all(r.token_count <= 1024 for r in rows)
    assert all(
        a.source_start < b.source_start <= a.source_end < b.source_end for a, b in pairwise(rows)
    )


@pytest.mark.parametrize("fence", ["~~~python", "```py", "```Python"])
def test_python_declarations_stay_intact_in_large_classes(fence, monkeypatch):
    monkeypatch.delenv("PROJECT_MEMORY_PYTHON_CAST", raising=False)
    methods = [
        f"    @check({i})\r\n    async def calculate_{i}(self):\r\n        return '结果 {i}'"
        for i in range(10)
    ]
    source = "class Example:\r\n" + "\r\n\r\n".join(methods)
    body = f"Before\r\n{fence}\r\n{source}\r\n{fence[:3]}\r\nAfter"
    settings = ChunkSettings(code_chars=90)
    rows = run([msg(1, "assistant", body)], settings)
    assert field(rows) == body
    assert all(r.chunk_kind == "code" and len("".join(r.content.split())) <= 90 for r in rows)
    assert all(any(method in r.content for r in rows) for method in methods)
    monkeypatch.setenv("PROJECT_MEMORY_PYTHON_CAST", "0")
    legacy = run([msg(1, "assistant", body)], settings)
    assert field(legacy) == body
    assert any(not any(method in r.content for r in legacy) for method in methods)


def test_python_oversized_definition_keeps_nested_declarations_and_comments():
    nested = [f"    def helper_{i}():\n        return {i} + 123" for i in range(9)]
    body = "~~~python\ndef outer():\n" + "\n    # detail\n".join(nested) + "\n~~~"
    rows = run([msg(1, "user", body)], ChunkSettings(code_chars=64))
    assert field(rows) == body
    assert all(any(fn in r.content for r in rows) for fn in nested)


@pytest.mark.parametrize(
    "source",
    [
        "~~~python\ndef x(:\n",
        "~~~js\nfunction x(){}",
        "~~~python\nx=" + "-" * 5000 + "1",
        "~~~python\ndef x():\n   pass\n" * 2,
    ],
)
def test_invalid_or_unsupported_python_keeps_line_fallback(source, monkeypatch):
    body = source + "\n# comment\n" * 10 + "~~~"
    settings = ChunkSettings(code_chars=35)
    rows = run([msg(1, "user", body)], settings)
    assert field(rows) == body
    monkeypatch.setenv("PROJECT_MEMORY_PYTHON_CAST", "0")
    assert [r.content for r in rows] == [r.content for r in run([msg(1, "user", body)], settings)]


def assert_protected(language, declarations, *, outer="", close="", marker="```"):
    source = "\n".join([outer, *declarations, close]).replace("\n", "\r\n")
    body = f"说明\r\n{marker}{language}\r\n{source}\r\n{marker}\r\n结束"
    budget = max(len("".join(fn.split())) for fn in declarations) + 3
    settings = ChunkSettings(code_chars=budget)
    rows = run([msg(1, "assistant", body)], settings)
    assert field(rows) == body == "".join(r.content for r in rows)
    assert all(body[r.source_start : r.source_end] == r.content for r in rows)
    assert all(r.chunk_kind == "code" and len("".join(r.content.split())) <= budget for r in rows)
    for fn in declarations:
        assert any(fn.replace("\n", "\r\n") in r.content for r in rows)


@pytest.mark.parametrize(
    ("language", "declaration"),
    [
        ("js", 'function fN(x) {\n  const s = "结果 }"; // {\n  return x + s;\n}'),
        ("js", "function halfN(x) {\n  return x / 2;\n}"),
        ("JavaScript", "const fN = x => {\n  return x + 123;\n};"),
        ("TS", "export const fN = (x: number): number => {\n  return x + 1;\n};"),
        (
            "typescript",
            "export async function fN(\n  x: number\n): Promise<number> {\n  return x;\n}",
        ),
        ("c", "static int fN(int x)\n{\n  /* }\n  { */ return x + 1;\n}"),
        ("go", "func (s *Server) F_N() string {\n  return `结果 }`\n}"),
        ("golang", "func fN(x int) int {\n  return x + 1\n}"),
        ("js", "class C_N {\n  method() {\n    return 123;\n  }\n}"),
    ],
)
def test_fenced_declarations_stay_whole(language, declaration):
    assert_protected(language, [declaration.replace("N", str(i)) for i in range(6)])


@pytest.mark.parametrize(
    ("outer", "head"), [("class C {", "async m"), ("function f() {", "function h")]
)
def test_oversized_declarations_keep_inner_functions(outer, head):
    methods = [f"  {head}{i}() {{\n    return 123;\n  }}" for i in range(6)]
    assert_protected("ts", methods, outer=outer, close="}", marker="~~~")


@pytest.mark.parametrize(
    ("language", "tail"),
    [
        ("js", "const t = `value ${x}`;"),
        ("js", "const pattern = /[}{]/;"),
        ("typescript", "/* unclosed"),
        ("go", "func broken() {"),
        ("c", "#define SUM(x) \\\n  (x + 1)"),
        ("c", 'char *s = "unterminated;'),
        pytest.param("js", "x" * 512_000, id="over-scan-limit"),
        ("java", ""),
    ],
)
def test_declaration_fallback_matches_plain_lines(language, tail):
    head = {"go": "func f() int", "c": "int f()"}.get(language, "function f()")
    body = f"~~~{language}\n" + (head + " {\n  return 123;\n}\n") * 6 + tail + "\n~~~"
    settings = ChunkSettings(code_chars=34)
    rows = run([msg(1, "user", body)], settings)
    unknown = body.replace(language, "x" * len(language), 1)
    baseline = run([msg(1, "user", unknown)], settings)
    assert [r.source_end for r in rows] == [r.source_end for r in baseline]
    assert field(rows) == body


def test_mixed_fences_and_unclosed_tail():
    js = "function calculate() {\n  return 12345;\n}"
    go = "func calculate() int {\n  return 12345\n}"
    body = "~~~js\n" + (js + "\n") * 3 + "~~~\n讨论\n```go\n" + (go + "\n") * 3 + "```"
    settings = ChunkSettings(code_chars=60)
    rows = run([msg(1, "user", body)], settings)
    assert field(rows) == body
    assert sum(r.content.count(js) for r in rows) == 3
    assert sum(r.content.count(go) for r in rows) == 3
    unclosed = body[:-3]
    baseline = run([msg(1, "user", unclosed.replace("```go", "```xx"))], settings)
    actual = run([msg(1, "user", unclosed)], settings)
    assert [r.source_end for r in actual] == [r.source_end for r in baseline]


@pytest.mark.parametrize(
    ("language", "head"),
    [("bash", "function deployN {"), ("sh", "deployN() \n{"), ("Shell", "deployN () {")],
)
def test_shell_functions_stay_whole(language, head):
    functions = [
        head.replace("N", str(i)) + '\n  echo "结果 }" # {\n  echo ${HOME}\n} # done'
        for i in range(6)
    ]
    assert_protected(language, functions)


@pytest.mark.parametrize("outer", ["", "deploy() {"])
def test_shell_continuations_stay_whole_even_inside_large_functions(outer):
    commands = [f"  echo step{i} \\\n    --name 'release' \\\n    --verbose" for i in range(6)]
    assert_protected("bash", commands, outer=outer, close="}" if outer else "")


@pytest.mark.parametrize("tail", ["cat <<EOF\n}\nEOF", 'echo "unfinished', "fn() {", "echo x \\"])
def test_uncertain_shell_uses_original_line_fallback(tail):
    body = "~~~bash\n" + "foo() {\n  echo ok\n}\n" * 6 + tail + "\n~~~"
    settings = ChunkSettings(code_chars=24)
    rows = run([msg(1, "user", body)], settings)
    baseline = run([msg(1, "user", body.replace("bash", "xxxx"))], settings)
    assert [r.source_end for r in rows] == [r.source_end for r in baseline]
    assert field(rows) == body
