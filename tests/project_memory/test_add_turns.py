"""Turns: one per Add request, with its question-and-answer skeleton (S1 writes them; see
test_add_segment for the stored rows and vectors)."""

from __future__ import annotations

from memos.project_memory.add_turns import request_turns, turn_skeleton


def _m(message_id, role, content="", tools=(), task="t1"):
    calls = [
        {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": "{}"}}
        for i, name in enumerate(tools)
    ]
    return {"message_id": message_id, "role": role, "content": content,
            "tool_calls": calls or None, "task_id": task}  # fmt: skip


def test_one_turn_per_request_without_system_messages():
    messages = [
        _m("s", "system", "rules"),
        _m("a0", "assistant", "earlier reply", task="t0"),
        _m("u1", "user", "把月报改成 UTC 时区"),
        _m("a1", "assistant", "", tools=["read_file", "edit_file"]),
        _m("t1", "tool", "done"),
        _m("a2", "assistant", "已改成 UTC。"),
        _m("u2", "user", "好的"),
        _m("a3", "assistant", "测试也过了。", tools=["run_tests", "read_file"]),
        _m("u3", "user", "再加一个导出目录参数", task="t2"),
    ]
    turns = request_turns(messages)
    assert [[m["message_id"] for m in turn] for turn in turns] == [
        ["a0"],
        ["u1", "a1", "t1", "a2", "u2", "a3"],
        ["u3"],
    ]
    assert turn_skeleton(turns[1]) == (
        "成员：把月报改成 UTC 时区\n好的\nAgent：测试也过了。\n工具：read_file、edit_file、run_tests"
    )
    assert turn_skeleton(turns[2]) == "成员：再加一个导出目录参数"
    assert turn_skeleton(turns[0]) == "Agent：earlier reply"
    assert request_turns([_m("s", "system", "only rules")]) == []
