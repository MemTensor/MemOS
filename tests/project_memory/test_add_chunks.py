"""Pure unit tests of the source chunker (Add 04): one request's messages -> message_chunks."""

from __future__ import annotations

import json

from datetime import datetime, timedelta, timezone
from itertools import pairwise

import pytest

from memos.configs.project_memory_limits import load_limits
from memos.project_memory.add_chunks import ChunkSettings, chunk_attachments, chunk_messages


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


def msg(seq, role, content="", *, tool_calls=None, attachments=None, chat_time=None):
    return {
        "message_id": f"m{seq}",
        "message_seq": seq,
        "role": role,
        "content": content,
        "tool_calls": tool_calls,
        "tool_call_id": "call" if role == "tool" else None,
        "attachments": attachments or [],
        "chat_time": chat_time or T0 + timedelta(seconds=seq),
    }


def call(name, **arguments):
    return [{"id": "call", "type": "function",
             "function": {"name": name, "arguments": json.dumps(arguments)}}]  # fmt: skip


def source(messages, ref):
    message = next(m for m in messages if m["message_id"] == ref.message_id)
    if ref.source_path == "/content":
        return message["content"]
    index = int(ref.source_path.split("/")[2])
    return message["attachments"][index]["text"]


def check_sources(messages, chunks):
    """Every chunk is the newline-joined slices of its source_refs, in its message range."""
    for chunk in chunks:
        slices = [source(messages, ref)[ref.start : ref.end] for ref in chunk.source_refs]
        assert chunk.content == "\n".join(slices)
        seqs = [m["message_seq"] for m in messages
                if m["message_id"] in {r.message_id for r in chunk.source_refs}]  # fmt: skip
        assert (chunk.message_seq_start, chunk.message_seq_end) == (min(seqs), max(seqs))
        assert chunk.token_count == words(chunk.content)
        assert (chunk.project_id, chunk.conversation_key) == ("p", "c")


def run(messages, settings=SMALL):
    chunks = chunk_messages("p", "c", messages, settings, count=words)
    check_sources(messages, chunks)
    return chunks


def test_adjacent_short_dialog_messages_merge_up_to_the_budget():
    messages = [
        msg(1, "system", "You are a coding agent"),
        msg(2, "user", "Raise the pool to 20 connections"),
        msg(3, "assistant", "Done, the pool now has 20 connections"),
        msg(4, "user", " ".join(["more"] * 15)),
    ]
    first, second = run(messages)
    assert [r.message_id for r in first.source_refs] == ["m2", "m3"]  # the system one is skipped
    assert first.chunk_kind == "dialog" and first.embed_status == "pending"
    assert first.prefix == "2026-11-19T10:00:02Z | user, assistant"
    assert [r.message_id for r in second.source_refs] == ["m4"]


def test_long_prose_is_split_at_paragraphs_with_overlap():
    paragraphs = [" ".join(f"p{i}w{j}" for j in range(8)) for i in range(12)]  # 96 words
    text = "\n\n".join(paragraphs)
    chunks = run([msg(1, "assistant", text)])
    assert len(chunks) > 3
    for before, after in pairwise(chunks):
        (a,), (b,) = before.source_refs, after.source_refs
        # Consecutive windows overlap by about 12% of the window (3 of 20 words), from a word
        # start; windows end at paragraph ends.
        assert words(text[b.start : a.end]) == 3 and text[b.start - 1].isspace()
        assert text[a.end : a.end + 2] in ("\n\n", "")
        assert words(before.content) <= SMALL.dialog_tokens
    assert chunks[0].source_refs[0].start == 0 and chunks[-1].source_refs[0].end == len(text)
    # A message under the split size stays whole even above the merge budget.
    (whole,) = run([msg(1, "user", " ".join(["w"] * 30))])
    assert whole.token_count == 30


def test_tool_calls_become_the_prefix_of_their_result():
    messages = [
        msg(1, "user", "Run the tests"),
        msg(2, "tool", "3 passed", tool_calls=call("bash", command="pytest -q", cwd="/repo")),
        msg(3, "tool", "", tool_calls=call("read_file", path="src/app.py")),  # no result
        msg(4, "assistant", "All green"),
    ]
    user, tool, reply = run(messages)
    assert (user.content, reply.content) == ("Run the tests", "All green")  # no merge across
    assert tool.chunk_kind == "tool" and tool.content == "3 passed"
    assert tool.prefix == "2026-11-19T10:00:02Z | tool | tool=bash cmd=pytest -q"
    path_prefix = run([msg(1, "tool", "x = 1", tool_calls=call("read", file_path="a/b.py"))])
    assert path_prefix[0].prefix.endswith("tool=read path=a/b.py")


def test_tool_chunk_uses_matching_call_without_changing_the_source_rows():
    messages = [
        msg(1, "assistant", tool_calls=call("read_file", path="src/app.py")),
        msg(2, "tool", "source text"),
    ]
    (chunk,) = run(messages)
    assert chunk.prefix.endswith("tool=read_file path=src/app.py")
    assert chunk.source_refs[0].message_id == "m2"
    assert messages[1]["tool_calls"] is None


def test_long_tool_output_windows_embed_only_ends_and_errors():
    lines = [f"line {i} ok" for i in range(60)]  # 3 words each, 180 words
    lines[25] = "ERROR: connection refused"
    output = "\n".join(lines)
    chunks = run([msg(1, "tool", output, tool_calls=call("bash", cmd="make test"))])
    assert len(chunks) >= 5
    assert all(c.chunk_kind == "tool" and c.token_count <= SMALL.tool_tokens for c in chunks)
    statuses = [c.embed_status for c in chunks]
    error_window = next(i for i, c in enumerate(chunks) if "ERROR" in c.content)
    assert statuses[0] == statuses[-1] == statuses[error_window] == "pending"
    assert {s for i, s in enumerate(statuses) if i not in (0, error_window, len(chunks) - 1)} == {
        "skipped"
    }
    assert all(c.content.endswith("ok") or "ERROR" in c.content for c in chunks)  # at line ends


def test_identical_tool_outputs_are_chunked_once():
    same = call("bash", cmd="git status")
    chunks = run(
        [
            msg(1, "tool", "nothing to commit", tool_calls=same),
            msg(2, "tool", "nothing to commit\n", tool_calls=same),
            msg(3, "tool", "1 file changed", tool_calls=same),
        ]
    )
    assert [c.source_refs[0].message_id for c in chunks] == ["m1", "m3"]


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
    assert merged.chunk_kind == "code" and merged.content == DIFF.rstrip("\n")
    assert "path=src/pool.py,README.md" in merged.prefix
    tight = ChunkSettings(**{**vars(SMALL), "code_chars": 80})
    chunks = run([msg(1, "tool", DIFF, tool_calls=call("bash", cmd="git diff"))], tight)
    assert len(chunks) > 2 and {c.chunk_kind for c in chunks} == {"code"}
    for chunk in chunks:
        assert len("".join(chunk.content.split())) <= 80
        # Every piece starts at a file, a hunk or the preamble, never inside a hunk.
        assert chunk.content.startswith(("Here is", "diff --git", "@@"))
    assert "tool=bash cmd=git diff" in chunks[0].prefix


def test_fenced_code_blocks_stay_whole_and_are_code_chunks():
    block = "```python\ndef size():\n    return 20\n```"
    text = f"Use this helper:\n\n{block}\n\nThen restart."
    (chunk,) = run([msg(1, "assistant", text)])
    assert chunk.chunk_kind == "code" and block in chunk.content
    tight = ChunkSettings(**{**vars(SMALL), "code_chars": 30})
    chunks = run([msg(1, "assistant", text)], tight)
    assert any(c.content == block for c in chunks)  # the block is never cut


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
    attachment = {"type": "file", "filename": "design.md", "status": "done", "text": MARKDOWN}
    image = {"type": "image", "status": "done", "url": "https://cdn/x.png",
             "text": "A chart.\n\nIt shows p95 at 120 ms."}  # fmt: skip
    pending = {"type": "image", "status": "pending", "url": "https://cdn/y.png"}
    message = msg(3, "user", "See attached", attachments=[attachment, pending, image])
    chunks = chunk_attachments("p", "c", message, SMALL, count=words)
    check_sources([message], chunks)
    assert {c.chunk_kind for c in chunks} == {"attachment"}
    paths = [c.source_refs[0].source_path for c in chunks]
    assert set(paths) == {"/attachments/0/text", "/attachments/2/text"}
    files = [c for c in chunks if c.source_refs[0].source_path == "/attachments/0/text"]
    assert any("| 1 | 2 |" in c.content and "|---|---|" in c.content for c in files)
    assert any("```sql\nSELECT 1;\n```" in c.content for c in files)
    assert files[0].prefix == "2026-11-19T10:00:03Z | user | design.md | Design"
    assert any(c.prefix.endswith("design.md | Design > Queue") for c in files)
    (picture,) = [c for c in chunks if c.source_refs[0].source_path == "/attachments/2/text"]
    assert picture.content == image["text"]  # one chunk per image description
    # Only the given positions are chunked (e.g. those parsed just now).
    only = chunk_attachments("p", "c", message, SMALL, count=words, positions=[2])
    assert [c.source_refs[0].source_path for c in only] == ["/attachments/2/text"]


def test_request_chunks_include_inline_file_text_and_never_cross_the_request():
    attachment = {"type": "file", "status": "done", "text": "Short spec.", "filename": "s.txt"}
    chunks = run([msg(5, "user", "Spec attached", attachments=[attachment]),
                  msg(6, "assistant", "Read it")])  # fmt: skip
    assert [c.chunk_kind for c in chunks] == ["dialog", "attachment"]
    assert chunks[1].message_seq_start == chunks[1].message_seq_end == 5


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
