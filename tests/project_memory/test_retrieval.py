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


def test_general_conventions_keep_original_scores_and_tool_candidates():
    from contextlib import nullcontext
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import Mock

    from memos.project_memory.store import RetrievalStore, Scope

    def hit(key, role, content, day=1, score=0.2):
        return SimpleNamespace(
            score=score,
            row=SimpleNamespace(
                id=key,
                message_id=key,
                project_id="p",
                conversation_key="c",
                message_seq=key,
                source_path="/content",
                role=role,
                content=content,
                chat_time=datetime(2026, 1, day, tzinfo=timezone.utc),
            ),
        )

    db = Mock()
    db.transaction.side_effect = lambda *_: nullcontext("cursor")
    db.savepoint.side_effect = lambda *_: nullcontext()
    store = RetrievalStore(db)
    scope = Scope("p", ("s",))
    filters = [object()]
    query = "Edit the parser. Follow the team's current conventions."
    db.search_message_rows_by_fulltext.side_effect = [
        [
            hit(1, "tool", "parser diagnostics", score=2.0),
            hit(2, "user", "We agreed to use UTC.", day=2),
        ],
        [],
    ]
    result = store.search_messages(scope, query, None, 1, 0.45, filters)
    assert [item["message_id"] for item in result] == [1]
    db.search_message_rows_by_fulltext.assert_called_once_with(
        "cursor", ["s"], query, top_k=20, filters=filters
    )


def test_policy_focus_uses_only_the_requested_subject():
    from memos.project_memory.store import _policy_focus

    assert _policy_focus("What are the current conventions?") == ""
    assert _policy_focus("Team rules for parsing") == ""
    assert _policy_focus("Coding standards for logging") == ""
    assert _policy_focus("Team-wide rules for parsing") == "for parsing"
    assert _policy_focus("按团队规范修改解析器") == "修改解析器"


def test_focused_search_preserves_scope_and_falls_back_on_timeout():
    from contextlib import nullcontext
    from threading import Barrier
    from types import SimpleNamespace
    from unittest.mock import Mock, call

    from memos.project_dbs.exceptions import QueryAbortedError
    from memos.project_memory.store import RetrievalStore, Scope

    db = Mock()
    db.transaction.side_effect = lambda *_: nullcontext("cursor")
    db.savepoint.side_effect = lambda *_: nullcontext()
    row = SimpleNamespace(
        project_id="p",
        conversation_key="c",
        message_id="first",
        message_seq=1,
        id="first",
        role="assistant",
        content="The build uses npm.",
    )
    filters = [object()]
    query = "Current conventions for build tools"
    started = Barrier(2, timeout=2)

    def search_text(cur, spaces, text, **kwargs):
        started.wait()
        if text != query:
            raise QueryAbortedError("timed out")
        return [SimpleNamespace(row=row, score=0.2)]

    db.search_message_rows_by_fulltext.side_effect = search_text
    store = RetrievalStore(db)
    try:
        result = store.search_messages(Scope("p", ("s",)), query, None, 5, 0.45, filters)
    finally:
        store.close()
    assert [item["message_id"] for item in result] == ["first"]
    db.search_message_rows_by_fulltext.assert_has_calls(
        [
            call("cursor", ["s"], query, top_k=20, filters=filters),
            call("cursor", ["s"], "for build tools", top_k=20, filters=filters),
        ],
        any_order=True,
    )


def test_evidence_keeps_conditions_conflicts_and_other_conversations():
    from types import SimpleNamespace

    from memos.project_memory.retrieval import _discount_echoes
    from memos.project_memory.store import Hit

    text = "Keep signed builds."
    source = SimpleNamespace(conversation_id="a", message_id="m", episode_id="e", quote=text)
    decision = SimpleNamespace(
        id="d", space_id="s", content=text, conflicts=[], extra=SimpleNamespace(sources=[source])
    )
    hit = Hit("decisions", {"id": "d"}, 1, decision=decision)
    msg = {"conversation_id": "a", "message_id": "m", "content": text, "relativity": 0.8}
    episode = {"space_id": "s", "id": "e", "content": text, "relativity": 0.9}
    partial = dict(msg, content=text + " Except for previews.")
    other = dict(msg, conversation_id="b")
    result = {
        "decisions": [{"id": "d", "relativity": 0.9, "status": 0}],
        "messages": [msg.copy(), partial, other],
        "episodes": [episode.copy(), dict(episode, space_id="t")],
    }

    def rank(query="release process"):
        _discount_echoes(result, [Hit("topics", {}, 1, entries=(hit,))], 1, 0.45, query)

    decision.conflicts = ["open"]
    rank()
    assert result["messages"][0] == msg and len(result["episodes"]) == 2
    decision.conflicts = []
    result["decisions"].insert(0, {"id": "another", "relativity": 1.0, "status": 0})
    rank()
    assert len(result["messages"]) == 3
    result["decisions"].pop(0)
    rank("Keep signed builds.")
    assert result["messages"][0] == msg and result["episodes"][0] == episode
    rank()
    assert result["messages"] == [partial, other]
    assert partial["content"].endswith("Except for previews.")
    assert 0.45 <= partial["relativity"] < other["relativity"] == 0.8
    source.quote = "Retain all signed releases."
    near = dict(msg, content=source.quote)
    result["messages"] = [near]
    rank()
    assert result["messages"] == [near]
    assert 0.45 <= near["relativity"] < 0.8
    assert result["episodes"] == [dict(episode, space_id="t")]


def test_mmr_keeps_original_ranking_if_no_similarity_and_preserves_objections():
    from types import SimpleNamespace

    from memos.project_memory.store import _diverse_entries

    def row(key, score):
        return (score, 0, {"id": key, "kind": "decision", "entry": SimpleNamespace(conflicts=[])})

    rows = [row("a", 0.9), row("b", 0.89), row("c", 0.86)]
    assert _diverse_entries(rows, 2, {}) == rows
    # Similarities above 0.7 can break a near tie within a single Topic.
    assert _diverse_entries(rows, 2, {("a", "b"): 0.8}) == [rows[0], rows[2], rows[1]]
    assert _diverse_entries(rows, 2, {("a", "b"): 0.7}) == rows
    rows[1][2]["entry"].conflicts.append("open")
    assert _diverse_entries(rows, 2, {("a", "b"): 0.99}) == rows


def test_mmr_skip_large_pool_and_preserve_order_on_timeout():
    from unittest.mock import Mock

    from memos.project_dbs.exceptions import QueryAbortedError
    from memos.project_memory.store import RetrievalStore

    db = Mock()
    store = RetrievalStore(db)
    rows = [(1.0, 0, {"id": str(i)}) for i in range(65)]
    original = rows.copy()
    store._diversify(None, [(rows, 6)], ["s"])
    db.savepoint.assert_not_called()
    assert rows == original
    rows.pop()
    db.savepoint.side_effect = QueryAbortedError("timeout")
    store._diversify(None, [(rows, 6)], ["s"])
    db.savepoint.assert_called_once()
    assert rows == original[:-1]
