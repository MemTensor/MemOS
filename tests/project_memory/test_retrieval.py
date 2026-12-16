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


def test_evidence_shortlist_covers_distinct_requirements_and_prefers_original_instruction():
    from types import SimpleNamespace

    from memos.project_memory.store import _row_messages

    rows = [
        ("ack", "assistant", "Use earlier API export settings for package public names."),
        ("export", "user", "Use earlier API export settings for package public names."),
        ("similar", "assistant", "I will use the API export settings for package public names."),
        ("docs", "user", "Update the developer reference when adding a public function."),
        ("annotations", "user", "All new test functions require a return annotation."),
    ]
    hits = [
        (
            0.99 - index * 0.02,
            SimpleNamespace(
                row=SimpleNamespace(
                    project_id="p",
                    conversation_key="c",
                    message_id=key,
                    message_seq=index,
                    role=role,
                    content=body,
                    turn_seq=index,
                ),
            ),
        )
        for index, (key, role, body) in enumerate(rows)
    ]

    result = _row_messages(
        hits, 3, "API export settings, developer reference, test return annotation"
    )
    assert {row["message_id"] for row in result} == {"export", "docs", "annotations"}


def test_current_policy_search_covers_later_team_updates_without_promoting_a_one_off():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from memos.project_memory.store import _row_messages

    rows = [
        (
            "legacy",
            2,
            "The team requires test comments, no docstrings. Keep the API export frozen.",
        ),
        ("test-current", 3, "We agreed all new tests get a one-line docstring from now on."),
        (
            "export-current",
            3,
            "From now on every public name is exported by the top-level package.",
        ),
        ("local-exception", 6, "Leave it out of the top-level package export for this one."),
    ]
    candidates = [
        (
            0.95 - index * 0.025,
            SimpleNamespace(
                row=SimpleNamespace(
                    project_id="p",
                    conversation_key="c",
                    message_id=key,
                    message_seq=index,
                    role="user",
                    content=body,
                    chat_time=datetime(2026, 3, day, tzinfo=timezone.utc),
                ),
            ),
        )
        for index, (key, day, body) in enumerate(rows)
    ]
    result = _row_messages(
        candidates,
        3,
        "Find the current team conventions covering test docstrings versus comments, top-level package exports.",
    )
    assert [row["message_id"] for row in result] == ["test-current", "export-current", "legacy"]


def test_balanced_message_priority_preserves_literal_tools_and_public_scores(monkeypatch):
    from types import SimpleNamespace

    from memos.project_memory.store import _row_messages

    def hit(role, score, body, seq):
        return score, SimpleNamespace(
            row=SimpleNamespace(
                project_id="p",
                conversation_key="c",
                message_id=role,
                message_seq=seq,
                role=role,
                content=body,
            )
        )

    hits = [
        hit("tool", 0.88, "deploy stage: incompatible release", 1),
        hit("user", 0.82, "deploy stage: wait for approval", 2),
    ]
    monkeypatch.delenv("PROJECT_MEMORY_BALANCED_EVIDENCE", raising=False)
    assert _row_messages(hits, 1, "deploy stage")[0]["message_id"] == "tool"
    monkeypatch.setenv("PROJECT_MEMORY_BALANCED_EVIDENCE", "1")
    result = _row_messages(hits, 1, "deploy stage")
    assert result[0]["message_id"] == "user"
    assert result[0]["relativity"] == 0.82
    assert _row_messages(hits, 1, "INCOMPATIBLE   RELEASE")[0]["message_id"] == "tool"
    assert _row_messages(hits[:1], 1, "what happened")[0]["relativity"] == 0.88
