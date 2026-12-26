"""Turns: the rows of one turn_seq and the skeleton its vector is made from."""

from __future__ import annotations

import json

import pytest

from memos.project_memory.add_turns import (
    EMBED_CHARS,
    embed_mode,
    group_turns,
    turn_embed_text,
    turn_skeleton,
)


def _m(seq, turn, role, content="", calls=None, call_id=None):
    return {"message_seq": seq, "turn_seq": turn, "role": role, "content": content,
            "tool_calls": calls, "tool_call_id": call_id}  # fmt: skip


def call(call_id, name, **arguments):
    return {"id": call_id, "type": "function",
            "function": {"name": name, "arguments": json.dumps(arguments)}}  # fmt: skip


def test_turns_are_the_message_rows_grouped_by_turn_seq():
    messages = [
        _m(1, 1, "user", "改时区"),
        _m(2, 1, "assistant", "好", calls=[call("c1", "edit_file", path="a.py")]),
        _m(3, 1, "tool", "done", call_id="c1"),
        _m(4, 2, "user", "再加导出"),
    ]
    turns = group_turns(messages)
    assert [[m["message_seq"] for m in turn] for turn in turns] == [[1, 2, 3], [4]]
    assert [turn[0]["turn_seq"] for turn in turns] == [1, 2]
    assert group_turns([]) == []


def test_skeleton_is_member_words_tool_lines_and_agent_replies():
    turn = [
        _m(1, 1, "user", "把月报改成 UTC 时区"),
        _m(2, 1, "assistant", "", calls=[call("c1", "read_file", path="src/report.py")]),
        _m(3, 1, "tool", "ok", call_id="c1"),
        _m(4, 1, "assistant", "已改成 UTC。"),
    ]
    assert turn_skeleton(turn) == (
        "Member: 把月报改成 UTC 时区\n"
        'Tools: read_file({"path": "src/report.py"}) → ok\n'
        "Agent: 已改成 UTC。"
    )
    assert turn_skeleton([_m(1, 1, "user", "只有成员")]) == "Member: 只有成员"
    assert turn_skeleton([]) == ""


def test_tool_lines_clip_long_arguments_and_keep_both_ends_of_results():
    args = "y" * 300
    result = "error: " + "z " * 200
    turn = [
        _m(1, 1, "assistant", "", calls=[{"id": "c", "function": {
            "name": "bash", "arguments": args}}]),
        _m(2, 1, "tool", result, call_id="c"),
    ]  # fmt: skip
    (line,) = turn_skeleton(turn).splitlines()
    assert line.startswith("Tools: bash(" + "y" * 80) and "…" in line
    assert " → " in line and len(line) < 2 * 80 + 100


def test_consecutive_calls_of_one_tool_compress_to_name_times_n():
    turn = [
        _m(1, 1, "user", "查两个文件", calls=[
            call("c1", "read_file", path="a.py"), call("c2", "read_file", path="b.py")]),
        _m(2, 1, "tool", "first result", call_id="c1"),
        _m(3, 1, "tool", "second result", call_id="c2"),
        _m(4, 1, "assistant", "两个都看了", calls=[call("c3", "run_tests", suite="unit")]),
    ]  # fmt: skip
    lines = turn_skeleton(turn).splitlines()
    assert lines[0] == "Member: 查两个文件"
    # The first call's head and the last reply's tail, on one line.
    assert lines[1] == 'Tools: read_file×2({"path": "a.py"}) → second result'
    assert lines[2] == 'run_tests({"suite": "unit"})'
    assert lines[3] == "Agent: 两个都看了"


def test_embed_text_is_the_skeletons_first_embed_chars(monkeypatch):
    long = "w" * (EMBED_CHARS + 500)
    messages = [_m(1, 1, "user", long)]
    assert turn_embed_text(messages) == turn_skeleton(messages)[:EMBED_CHARS]
    assert len(turn_embed_text(messages)) == EMBED_CHARS
    monkeypatch.delenv("PROJECT_MEMORY_TURN_EMBED_MODE", raising=False)
    assert embed_mode() == "skeleton"
    monkeypatch.setenv("PROJECT_MEMORY_TURN_EMBED_MODE", "summary")
    assert embed_mode() == "summary"  # not implemented: the skeleton stands in
    assert turn_embed_text([_m(1, 1, "user", "hi")]) == "Member: hi"
    monkeypatch.setenv("PROJECT_MEMORY_TURN_EMBED_MODE", "other")
    with pytest.raises(ValueError, match="PROJECT_MEMORY_TURN_EMBED_MODE"):
        embed_mode()
