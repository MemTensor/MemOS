"""Shared Add defaults must agree across direct and scheduled calls."""

from inspect import signature

from memos.project_memory import config
from memos.project_memory.add_boundary import CloseRules
from memos.project_memory.add_chunks import ChunkSettings
from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.add_queue.steps.common import StepContext
from memos.project_memory.add_runtime import RuntimeSettings


def test_window_defaults_and_runtime_overrides(monkeypatch):
    assert RuntimeSettings is config.RuntimeSettings
    for key in ("input_budget", "experience_extra_budget"):
        expected = getattr(RuntimeSettings(), key)
        assert signature(extract_episode).parameters[key].default == expected
        assert getattr(StepContext(None, None), key) == expected
    monkeypatch.setenv("PROJECT_MEMORY_INPUT_BUDGET", "1536")
    assert RuntimeSettings.from_env().input_budget == 1536
    assert config.extraction_chars(1536) == 3072
    assert config.extraction_chars(1) == 256


def test_episode_limits_are_independent_of_extraction(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_EPISODE_MAX_TOKENS", "17")
    assert CloseRules.from_env().max_characters == 34
    assert CloseRules().max_characters == 2 * config.EPISODE_MAX_TOKENS
    assert ChunkSettings() == ChunkSettings.from_limits()


def test_topic_recall_and_routing_use_shared_thresholds():
    from memos.project_memory import add_algorithm, add_index, add_merge, entry_routing

    for recall in (add_index.ranked_topics, add_algorithm.recall_candidates):
        assert signature(recall).parameters["limit"].default == config.TOPIC_RECALL_LIMIT
    assert f"{config.SHARED_ENTRY_CONFIDENCE:.2f}" in add_merge._ROUTING_RULES
    assert entry_routing._SHARED_CONFIDENCE == config.SHARED_ENTRY_CONFIDENCE


def test_assignment_channel_weights_affect_ranking(monkeypatch):
    from memos.project_memory.add_algorithm import recall_candidates

    episode = {"space_id": "s", "episode_summary": "exports"}
    topics = [
        {"id": "a", "space_id": "s", "topic_name": "exports"},
        {"id": "b", "space_id": "s", "topic_name": "unrelated"},
    ]
    monkeypatch.setitem(config.TOPIC_RECALL_WEIGHTS, "index", 10.0)
    assert recall_candidates(episode, topics, [(1, topics[1])])[0]["id"] == "b"
    monkeypatch.setitem(config.TOPIC_RECALL_WEIGHTS, "index", 0.1)
    assert recall_candidates(episode, topics, [(1, topics[1])])[0]["id"] == "a"


def test_review_and_write_input_limits_follow_add_config(monkeypatch):
    from unittest.mock import Mock

    from memos.project_memory import entry_recall, merge_experience
    from memos.project_memory.extract import decision_review, timeline_checks

    monkeypatch.setattr(config, "USER_LANGUAGE_SAMPLE_CHARS", 4)
    assert (
        timeline_checks.latest_user_sample([{"role": "user", "content": "Please export"}]) == "Plea"
    )
    monkeypatch.setattr(config, "DECISION_REVIEW_CONTEXT_CHARS", 2)
    candidate = decision_review._candidate(
        {"source_refs": [{"start": 4, "end": 8}], "message_text": "abcdruleefgh", "quote": "rule"},
        1,
    )
    assert (candidate["before"], candidate["after"]) == ("cd", "ef")
    assert entry_recall.DEFAULT_LIMIT == config.S4_ENTRY_RECALL_LIMIT
    monkeypatch.delenv("PROJECT_MEMORY_ADD_S4_EXPERIENCE_CONTEXT_CHARS", raising=False)
    monkeypatch.setattr(config, "S4_EXPERIENCE_CONTEXT_CHARS", 3)
    card = Mock()
    card.card.return_value = {"why": "Inspect results"}
    assert merge_experience._card_view(card)["why"] == "Ins"
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_EXPERIENCE_CONTEXT_CHARS", "5")
    assert merge_experience._card_view(card)["why"] == "Inspe"
