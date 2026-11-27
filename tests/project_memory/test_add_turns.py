from __future__ import annotations

from types import SimpleNamespace

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_turns import backfill_turns, embed_turns, group_turns, turn_skeleton
from tests.project_memory import test_add_store
from tests.project_memory.test_add_acceptance import _spaces


add_store = test_add_store.add_store


def _m(message_id, role, content="", tools=()):
    calls = [
        {"id": f"c{i}", "type": "function", "function": {"name": name, "arguments": "{}"}}
        for i, name in enumerate(tools)
    ]
    return {"message_id": message_id, "role": role, "content": content, "tool_calls": calls or None}


def test_turns_start_at_member_words_and_absorb_short_ones():
    messages = [
        _m("s", "system", "rules"),
        _m("a0", "assistant", "earlier reply"),
        _m("u1", "user", "把月报改成 UTC 时区"),
        _m("a1", "assistant", "", tools=["read_file", "edit_file"]),
        _m("t1", "tool", "done"),
        _m("a2", "assistant", "已改成 UTC。"),
        _m("u2", "user", "好的"),
        _m("a3", "assistant", "测试也过了。", tools=["run_tests", "read_file"]),
        _m("u3", "user", "再加一个导出目录参数"),
    ]
    turns = group_turns(messages)
    assert [[m["message_id"] for m in turn] for turn in turns] == [
        ["a0"],
        ["u1", "a1", "t1", "a2", "u2", "a3"],
        ["u3"],
    ]
    assert turn_skeleton(turns[1]) == (
        "成员：把月报改成 UTC 时区\n好的\nAgent：测试也过了。\n工具：read_file、edit_file、run_tests"
    )
    assert turn_skeleton(turns[2]) == "成员：再加一个导出目录参数"


def _add(task_id, messages):
    return SimpleNamespace(
        project_id="project-a",
        task_id=task_id,
        user_id="member-a",
        space_ids=["space-a"],
        conversation_id="chat",
        messages=messages,
    )


def _turns(store):
    with store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT turn_id, message_ids, content, embedding IS NOT NULL AS embedded
               FROM turns ORDER BY turn_id"""
        )
        return cursor.fetchall()


def test_acceptance_keeps_turns_and_worker_fills_vectors(add_store):
    _spaces(add_store, "space-a")
    accept = AddAcceptance(add_store)
    accept.accept(
        _add(
            "t1",
            [
                {"role": "user", "message_id": "u1", "content": "把月报改成 UTC 时区"},
                {"role": "assistant", "message_id": "a1", "content": "正在改。"},
            ],
        )
    )
    assert _turns(add_store) == [
        {
            "turn_id": "u1",
            "message_ids": ["u1", "a1"],
            "content": "成员：把月报改成 UTC 时区\nAgent：正在改。",
            "embedded": False,
        }
    ]

    calls = []

    def embedder(texts):
        calls.append(texts)
        return [[1.0, 0.0, 0.0] for _ in texts]

    assert embed_turns(add_store, embedder, "project-a", "chat", ["a1"]) == 1
    assert embed_turns(add_store, embedder, "project-a", "chat", ["a1"]) == 0
    assert len(calls) == 1

    # The Agent's reply continues in the next request, then a short "ok" and a new question.
    accept.accept(
        _add(
            "t2",
            [
                {"role": "assistant", "message_id": "a2", "content": "已改成 UTC。"},
                {"role": "user", "message_id": "u2", "content": "ok"},
                {"role": "assistant", "message_id": "a3", "content": "测试也过了。"},
                {"role": "user", "message_id": "u3", "content": "再加一个导出目录参数"},
            ],
        )
    )
    rows = _turns(add_store)
    assert [(r["turn_id"], r["message_ids"], r["embedded"]) for r in rows] == [
        ("u1", ["u1", "a1", "a2", "u2", "a3"], False),
        ("u3", ["u3"], False),
    ]
    assert rows[0]["content"] == "成员：把月报改成 UTC 时区\nok\nAgent：测试也过了。"

    # A replay adds nothing and keeps the vectors.
    assert embed_turns(add_store, embedder, "project-a", "chat", ["a2", "u3"]) == 2
    accept.accept(
        _add("t3", [{"role": "user", "message_id": "u3", "content": "再加一个导出目录参数"}])
    )
    assert all(row["embedded"] for row in _turns(add_store))


def test_embedding_failure_leaves_turns_for_later(add_store):
    _spaces(add_store, "space-a")
    AddAcceptance(add_store).accept(
        _add("t1", [{"role": "user", "message_id": "u1", "content": "导出 CSV"}])
    )

    def broken(texts):
        raise RuntimeError("provider down")

    assert embed_turns(add_store, broken, "project-a", "chat", ["u1"]) == 0
    assert embed_turns(add_store, None, "project-a", "chat", ["u1"]) == 0
    assert _turns(add_store)[0]["embedded"] is False


def test_backfill_builds_turns_for_stored_conversations(add_store):
    _spaces(add_store, "space-a")
    AddAcceptance(add_store).accept(
        _add(
            "t1",
            [
                {"role": "user", "message_id": "u1", "content": "导出 CSV"},
                {"role": "assistant", "message_id": "a1", "content": "好。"},
                {"role": "user", "message_id": "u2", "content": "加上表头说明"},
            ],
        )
    )
    expected = _turns(add_store)
    with add_store.transaction() as cursor:
        cursor.execute("DELETE FROM turns")
        assert backfill_turns(cursor) == 1
        assert backfill_turns(cursor) == 0
    assert _turns(add_store) == expected
