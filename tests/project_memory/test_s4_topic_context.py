"""Candidate context follows the actual Topic membership, including unfiled input."""

from unittest.mock import Mock

import pytest

from memos.project_memory.topic_context import enrich_decisions, invalid_action_retries, topic_cards


def test_topic_context_is_bounded_and_scoped(monkeypatch):
    topics = {
        "dev": {
            "id": "dev",
            "topic_name": "Developer guide",
            "topic_summary": "x" * 500,
            "timeline": [
                {"content": "secret", "chat_time": "2025-01-01"},
                {"content": "current", "chat_time": "2025-02-01"},
            ],
        },
        "legal": {"topic_name": "Contracts", "topic_summary": "Terms"},
    }
    assert topic_cards(topics, ["dev", "dev", "gone"]) == [
        {"id": "dev", "title": "Developer guide", "summary": "x" * 240}
    ]
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_TOPIC_TIMELINE_LIMIT", "1")
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_TOPIC_TIMELINE_CHARS", "4")
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_TOPIC_SUMMARY_CHARS", "3")
    assert topic_cards(topics, ["dev"]) == [
        {"id": "dev", "title": "Developer guide", "summary": "xxx", "timeline": ["curr"]}
    ]


def test_decision_context_has_no_phantom_unfiled_topic():
    cur = Mock()
    cur.fetchall.return_value = [{"id": "dev", "topic_name": "Code", "topic_summary": "Editors"}]
    plan = [
        {
            "topic": {"id": "unfiled"},
            "topicless": True,
            "episodes": [{"id": "e", "episode_summary": "docs"}],
        }
    ]
    new = {"k": {"episode_id": "e", "topic_ids": []}}
    prior = [{"id": "d", "topic_ids": ["dev"]}]
    enrich_decisions(cur, "space", plan, new, prior)
    assert new["k"]["episode_summary"] == "docs"
    assert not new["k"].get("topics")
    assert prior[0]["topics"] == [{"id": "dev", "title": "Code", "summary": "Editors"}]
    assert cur.execute.call_args.args[1] == ("space", ["dev"])


@pytest.mark.parametrize(
    "setting,value",
    [
        ("TOPIC_TIMELINE_LIMIT", "6"),
        ("TOPIC_TIMELINE_CHARS", "0"),
        ("TOPIC_SUMMARY_CHARS", "-1"),
        ("INVALID_ACTION_RETRIES", "oops"),
    ],
)
def test_invalid_limits(monkeypatch, setting, value):
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_" + setting, value)
    with pytest.raises(ValueError, match=setting):
        if setting == "INVALID_ACTION_RETRIES":
            invalid_action_retries()
        else:
            topic_cards({"x": {}}, ["x"])


def test_configurable_repair(monkeypatch):
    monkeypatch.delenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", raising=False)
    assert invalid_action_retries() == 1
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", "0")
    assert invalid_action_retries() == 0


def test_select_compares_topic_context_before_routing():
    from unittest.mock import Mock

    from memos.project_memory.decision_select import (
        inline_inputs,
        inline_instructions,
        select_decisions,
    )
    from memos.project_memory.judge import Answer
    from tests.project_memory.test_decision_select import history, incoming, model

    old = [
        dict(history("a"), topics=[{"title": "Contracts"}]),
        dict(history("b"), topics=[{"title": "Development"}]),
    ]
    new = [dict(incoming("c"), episode_summary="Development", topics=[{"title": "Code"}])]
    hub = Mock()
    hub.judge.return_value = {"c": Answer("c", "none")}
    select_decisions(hub, old, new)
    payload = hub.judge.call_args.args[1]
    assert payload["history_topics"] == {"a": old[0]["topics"], "b": old[1]["topics"]}
    assert payload["incoming"][0]["episode_summary"] == "Development"
    assert payload["incoming"][0]["topics"] == new[0]["topics"]
    local, engine = model({})
    selected, pending = select_decisions(local, old, new)
    engine.generate.assert_not_called()
    assert inline_inputs(selected, pending)["history_topics"] == payload["history_topics"]
    assert "history_topics" in inline_instructions()


def test_experience_context_still_bounds_live_fields(monkeypatch):
    from memos.project_memory.merge_experience import _card_view
    from memos.project_memory.types import ExperienceCard

    card = ExperienceCard(id="X", task="timeout")
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_EXPERIENCE_CONTEXT_CHARS", "4")
    assert _card_view(card)["task"] == "time"
    assert card.task == "timeout"
