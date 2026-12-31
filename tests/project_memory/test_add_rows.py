"""Pure unit tests of the messages rows (Add 04): a message -> rows of its fields -> the message."""

from __future__ import annotations

import json

from datetime import datetime, timedelta, timezone
from itertools import pairwise

from memos.project_dbs.message_rows import join_field, rebuild_messages
from memos.project_memory.add_chunks import ChunkSettings
from memos.project_memory.add_rows import (
    attachment_text_rows,
    message_rows,
    produces_rows,
    rows_of_messages,
)


T0 = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)
SMALL = ChunkSettings(
    dialog_tokens=20,
    split_tokens=40,
    overlap_percent=12,
    tool_tokens=30,
    code_chars=200,
    section_min_tokens=10,
    section_max_tokens=25,
)


def words(text: str) -> int:
    return len(text.split())


def msg(seq, role, content="", *, turn=1, tool_calls=None, call_id=None, attachments=None):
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
        "tool_call_id": call_id,
        "attachments": attachments or [],
        "chat_time": T0 + timedelta(seconds=seq),
        "accept_time": T0,
        "task_id": "t",
    }


def call(call_id, name, **arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}  # fmt: skip


def rows(*messages):
    return rows_of_messages(list(messages), settings=SMALL, count=words)


def round_trip(*messages):
    out = rebuild_messages(
        [{**row.model_dump(), "chunk_seq": n} for n, row in enumerate(rows(*messages), 1)]
    )
    keys = ("message_id", "message_seq", "role", "content", "tool_calls", "tool_call_id")
    return [{k: m[k] for k in keys} for m in out], out


def test_one_row_per_field_and_never_across_messages():
    got = rows(
        msg(1, "user", "Ship the export"),
        msg(2, "user", "and its retry"),
        msg(3, "assistant", "Done.", tool_calls=[call("c1", "read_file", path="src/a.py")]),
    )
    assert [(r.message_id, r.source_path, r.chunk_kind, r.embed_status) for r in got] == [
        ("m1", "/content", "dialog", "pending"),
        ("m2", "/content", "dialog", "pending"),
        ("m3", "/content", "dialog", "pending"),
        ("m3", "/tool_calls/0/function/arguments", "tool", "skipped"),
    ]
    args = got[3]
    assert (args.tool_name, args.tool_call_id) == ("read_file", "c1")
    assert args.content == json.dumps({"path": "src/a.py"})
    assert args.prefix.endswith("assistant | tool=read_file path=src/a.py")
    assert got[0].prefix == "2026-11-19T10:00:01Z | user"
    assert all(r.turn_seq == 1 and r.task_id == "t" for r in got)


def test_tool_reply_names_its_call_and_embeds_only_the_ends_and_errors():
    log = "\n".join(f"line {i} {'error: boom' if i == 20 else 'ok'} " + "x " * 8 for i in range(40))
    got = rows(
        msg(1, "assistant", "", tool_calls=[call("c1", "bash", command="make test")]),
        msg(2, "tool", log, call_id="c1"),
    )
    replies = [r for r in got if r.message_seq == 2]
    assert len(replies) > 3
    assert {(r.tool_name, r.tool_call_id, r.chunk_kind) for r in replies} == {
        ("bash", "c1", "tool")
    }
    assert "tool=bash cmd=make test" in replies[0].prefix
    statuses = [r.embed_status for r in replies]
    assert statuses[0] == statuses[-1] == "pending"
    erroring = [r for r in replies if "error: boom" in r.content]
    assert erroring and all(r.embed_status == "pending" for r in erroring)
    assert "skipped" in statuses
    assert join_field([r.model_dump() for r in replies]) == log


def test_long_prose_overlaps_and_code_is_cut_per_section():
    prose = "\n\n".join(" ".join(f"w{p}_{i}" for i in range(15)) for p in range(8))
    diff = "\n".join(
        [
            "Patch:",
            "diff --git a/src/a.py b/src/a.py",
            "@@ -1 +1 @@",
            "-old",
            "+new " + "y" * 150,
            "diff --git a/src/b.py b/src/b.py",
            "@@ -1 +1 @@",
            "+other " + "z" * 150,
        ]
    )
    got = rows(msg(1, "user", prose), msg(2, "assistant", diff))
    dialog = [r for r in got if r.message_seq == 1]
    assert len(dialog) > 1 and all(r.chunk_kind == "dialog" for r in dialog)
    assert any(a.source_end > b.source_start for a, b in pairwise(dialog))
    code = [r for r in got if r.message_seq == 2]
    assert {r.chunk_kind for r in code} == {"code"}
    assert any("path=src/b.py" in r.prefix for r in code)
    for field, text in ((dialog, prose), (code, diff)):
        assert (field[0].source_start, field[-1].source_end) == (0, len(text))
    assert join_field([r.model_dump() for r in dialog]) == prose
    assert join_field([r.model_dump() for r in code]) == diff


def test_attachments_get_a_placeholder_until_parsed():
    pending = {"part_index": 1, "type": "file", "url": "https://x/a.pdf", "status": "pending"}
    file = {"part_index": 2, "type": "file", "filename": "notes.md", "status": "done",
            "inline_text": "# Notes\n\nKeep it", "text": "# Notes\n\nKeep it"}  # fmt: skip
    got = rows(msg(1, "user", "see attached", attachments=[pending, file]))
    placeholder, inline = got[1], got[2]
    assert (placeholder.source_path, placeholder.content, placeholder.embed_status) == (
        "/attachments/0/text",
        "",
        "skipped",
    )
    assert placeholder.attachment.status == "pending"
    assert (inline.source_path, inline.content, inline.embed_status) == (
        "/attachments/1/text",
        "# Notes\n\nKeep it",
        "pending",
    )
    assert inline.attachment.status == "done" and inline.attachment.inline_text is None
    assert inline.prefix.endswith("user | notes.md | Notes")

    parsed = placeholder.model_copy(
        update={"turn_embedding": [1.0], "turn_embed_status": "done", "chunk_seq": 7}
    )
    text = "\n\n".join(f"## Part {i}\n\n" + "word " * 12 for i in range(4))
    filled = attachment_text_rows(parsed, text, [{"page": 1}], settings=SMALL, count=words)
    assert filled[0].id == placeholder.id and filled[0].chunk_seq == 7
    assert len(filled) > 1 and len({r.id for r in filled}) == len(filled)
    assert all(r.attachment.status == "done" for r in filled)
    assert all(r.turn_embedding == [1.0] and r.turn_embed_status == "done" for r in filled)
    assert filled[0].attachment.locations[0].model_dump() == {"page": 1}
    assert join_field([r.model_dump() for r in filled]) == text


def test_messages_without_rows():
    assert not produces_rows(msg(1, "system", "rules"))
    for message in (msg(1, "user", "  \n "), msg(1, "tool", "", call_id="c")):
        assert produces_rows(message)
        (row,) = message_rows(message)
        assert (row.content, row.embed_status) == (message["content"], "skipped")
    assert produces_rows(msg(1, "assistant", "", tool_calls=[call("c", "noop")]))
    assert produces_rows(msg(1, "user", "", attachments=[{"type": "image", "status": "pending"}]))
    assert message_rows(msg(1, "system", "rules")) == []


def test_round_trip_gives_the_fields_back():
    prose = "  Lead blank\n\n" + "\n\n".join("para " * 12 for _ in range(6)) + "\n"
    calls = [call("c1", "edit", path="a.py"), {**call("c2", "noop"), "function": {
        "name": "noop", "arguments": ""}}]  # fmt: skip
    messages = [
        msg(1, "user", prose),
        msg(2, "assistant", "Editing.", tool_calls=calls),
        msg(3, "tool", "ok\n\nwritten", call_id="c1"),
        msg(5, "user", "thanks", turn=2),
    ]
    out, whole = round_trip(*messages)
    assert out == [
        {"message_id": m["message_id"], "message_seq": m["message_seq"], "role": m["role"],
         "content": m["content"], "tool_calls": m["tool_calls"],
         "tool_call_id": m["tool_call_id"]}
        for m in messages
    ]  # fmt: skip
    assert [m["turn_seq"] for m in whole] == [1, 1, 1, 2]


def test_oversized_atomic_rows_preserve_every_embedded_codepoint():
    from memos.project_memory.add_chunks import EMBED_CHARS
    from memos.project_memory.add_vectors import _row_text

    for body in [
        'const payload = "head' + "字😀" * 6000 + "middle" + "z" * 8200 + '"; tailMarker()',
        json.dumps({"head": "x" * 13000, "tailMarker": 1}),
    ]:
        source = "\x60\x60\x60js\n" + body + "\n\x60\x60\x60"
        rows = message_rows(msg(1, "user", source))
        assert join_field([r.model_dump() for r in rows]) == source
        for r in rows:
            assert source[r.source_start : r.source_end] == r.content
            assert _row_text(r) == r.prefix + "\n" + r.content
            assert len(_row_text(r)) <= EMBED_CHARS
        assert any("tailMarker" in _row_text(r) for r in rows)


def test_final_prefix_sets_the_exact_vector_boundary():
    from memos.project_memory.add_chunks import EMBED_CHARS
    from memos.project_memory.add_rows import MESSAGE_FIELDS, _Rows

    base = msg(1, "user")
    for length in [10, 10000]:
        rows = _Rows({key: base[key] for key in MESSAGE_FIELDS}, len)

        def add(text, rows=rows, length=length):
            rows.rows.clear()
            rows.add("/content", text, [(0, len(text), "code", ("a" * length,), "pending")])

        add("a")
        budget = EMBED_CHARS - len(rows.rows[0].prefix) - 1
        assert budget > 0
        add("a" * budget)
        assert len(rows.rows) == 1
        add("a" * budget + "😀")
        assert [row.content for row in rows.rows] == ["a" * budget, "😀"]
