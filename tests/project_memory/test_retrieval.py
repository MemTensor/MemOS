from memos.project_memory.index import terms


def test_chinese_and_error_codes_are_searchable():
    indexed = set(terms("写入失败，错误码 HTTP_409"))
    assert {"写入", "失败", "错误", "误码", "http_409"} <= indexed


def test_mixed_ranks_favor_current_session_then_distinct_content():
    from memos.project_memory.retrieval import mix
    from memos.project_memory.store import Hit

    lanes = [
        [
            Hit(
                "topic_detail_list",
                {"id": "a", "topic_summary": "SQLite migration", "relativity": 0.7},
                1,
                True,
            )
        ],
        [
            Hit("memory_detail_list", {"id": "b", "memory": "SQLite migration"}, 1),
            Hit("memory_detail_list", {"id": "c", "memory": "rollback procedure"}, 0.8),
        ],
    ]
    selected, truncated = mix(lanes, 2)
    assert [hit.data["id"] for hit in selected] == ["a", "c"] and truncated
    assert selected[0].data["relativity"] == 0.7
    assert "relativity" not in selected[1].data


def test_time_budgets_scale_from_the_environment(monkeypatch):
    from memos.project_memory.views import budget

    monkeypatch.delenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", raising=False)
    assert budget(0.46) == 0.46
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "4")
    assert budget(0.10) == 0.4


def test_skeleton_is_the_turn_vector_input():
    from memos.project_memory.add_turns import group_turns, turn_skeleton

    messages = [
        {"message_seq": 1, "turn_seq": 1, "role": "user", "content": "inspect build"},
        {
            "message_seq": 2,
            "turn_seq": 1,
            "role": "assistant",
            "content": "checking",
            "tool_calls": [{"id": "c", "function": {"name": "build", "arguments": "verbose args"}}],
        },
        {
            "message_seq": 3,
            "turn_seq": 1,
            "role": "tool",
            "content": "verbose output",
            "tool_call_id": "c",
        },
        {"message_seq": 4, "turn_seq": 1, "role": "assistant", "content": "all tests passed"},
    ]
    for message in messages:
        message["task_id"] = "task"
    (turn,) = group_turns(messages)
    assert [m["message_seq"] for m in turn] == [1, 2, 3, 4]
    content = turn_skeleton(turn)
    assert all(s in content for s in ("inspect build", "build", "checking", "all tests passed"))
    assert "verbose args" in content and "verbose output" in content


def test_retrieval_without_project_db_fails_at_startup(monkeypatch):
    """The reads go through project_db: a pool alone (add store or DSN) cannot serve them."""
    from types import SimpleNamespace
    from unittest.mock import Mock

    import pytest

    from fastapi import FastAPI

    from memos.api.handlers.project_retrieval import project_retrieval_lifespan
    from memos.exceptions import ConfigurationError

    app = FastAPI()
    with (
        pytest.raises(ConfigurationError, match="project_db"),
        project_retrieval_lifespan(app, {"project_add_store": SimpleNamespace(pool=Mock())}),
    ):
        pass
    assert getattr(app.state, "project_retrieval", None) is None
    with project_retrieval_lifespan(app, {}):  # no database at all: retrieval stays off
        assert getattr(app.state, "project_retrieval", None) is None
