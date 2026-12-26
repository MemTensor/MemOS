"""Jev screens new deliverables for a whole Formation batch before assignment."""

from unittest.mock import Mock

import pytest
import requests

from memos.project_dbs.exceptions import LeaseLostError
from memos.project_memory import judge
from memos.project_memory.judge import Answer, JevBackend, ModelHub


@pytest.fixture
def batch():
    return {
        "episodes": [
            {
                "id": "e1",
                "summary": "Cover art",
                "evidence": [{"kind": "decision", "quote": "Use a woodcut."}],
                "work_evidence_sufficient": True,
            },
            {"id": "e2", "summary": "Change export format", "work_evidence_sufficient": True},
            {"id": "e3", "summary": "What is the status?", "work_evidence_sufficient": False},
        ],
        "links": [{"episode_ids": ["e1", "e2"], "signals": ["same_conversation"]}],
        "existing_topics": [{"id": "t", "title": "Export format", "episode_ids": ["e1", "e2"]}],
    }


def test_new_topics_use_one_topic_jev_batch_including_episodes_with_no_candidate(
    batch, monkeypatch
):
    from memos.project_memory.formation_judge import creation_choices

    post = Mock()
    post.return_value.json.return_value = {
        "answers": {"e1": {"choice": "create", "confidence": 0.6}, "e2": "assign", "e3": "stage"}
    }
    monkeypatch.setattr(judge.requests, "post", post)
    llm = Mock()
    hub = ModelHub(llm, {"topic": JevBackend("https://example.invalid"), "segment": Mock()})
    assert creation_choices(hub, batch, "Cover art is a separate project.") == {
        "e1": "create",
        "e2": "assign",
        "e3": "stage",
    }
    post.assert_called_once()
    body = post.call_args.kwargs["json"]
    assert body["scope"] == "episode.formation.create"
    assert "Cover art is a separate project." in body["state"]["rules"]
    assert "rules" not in batch
    for field, value in batch.items():
        assert body["state"][field] == value
    assert set(body["questions"]) == {"e1", "e2", "e3"}
    for eid, question in body["questions"].items():
        assert question["type"] == "choice"
        assert set(question["criteria"]) == {"create", "assign", "stage"}
        assert eid in question["question"]
    llm.generate.assert_not_called()


def test_creation_even_in_empty_space_needs_evidence_and_respects_uncertainty(batch):
    from memos.project_memory.formation_judge import creation_choices

    backend = Mock()
    backend.answer.return_value = {
        "e1": Answer("e1", "create", confidence=0.59),
        "e2": Answer("e2", "create"),
        "e3": Answer("e3", "stage"),
    }
    assert creation_choices(ModelHub(jev=backend), {**batch, "existing_topics": []}, "") == {
        "e1": "stage",
        "e2": "create",
        "e3": "stage",
    }
    backend.answer.assert_called_once()


@pytest.mark.parametrize(
    "reply",
    [
        b'{"answers":{"e1":"create","e2":"assign"}}',
        b'{"e1":"create","e2":"assign","e3":"stage","e4":"assign"}',
        b'{"e1":"create","e1":"stage","e2":"assign","e3":"stage"}',
        b'{"e1":"create","e2":"wrong","e3":"stage"}',
        b'{"e1":{"choice":"create","confidence":true},"e2":"assign","e3":"stage"}',
        b'{"e1":{"choice":"create","confidence":NaN},"e2":"assign","e3":"stage"}',
        b'{"e1":"create","e2":{"choice":[]},"e3":"stage"}',
    ],
)
def test_invalid_jev_response_defers_the_entire_creation_decision_to_caller(
    batch, monkeypatch, reply
):
    from memos.project_memory.formation_judge import creation_choices

    response = requests.Response()
    response.status_code = 200
    response._content = reply
    monkeypatch.setattr(judge.requests, "post", Mock(return_value=response))
    hub = ModelHub(jev=JevBackend("https://example.invalid"))
    assert creation_choices(hub, batch, "") is None


def test_absent_or_failing_jev_never_grants_creation_or_swallows_lost_ownership(batch, monkeypatch):
    from memos.project_memory.formation_judge import creation_choices

    post = Mock(side_effect=[requests.Timeout(), LeaseLostError("cancelled")])
    monkeypatch.setattr(judge.requests, "post", post)
    assert creation_choices(ModelHub(jev={}), batch, "") is None
    hub = ModelHub(jev=JevBackend("https://example.invalid"))
    assert creation_choices(hub, batch, "") is None
    with pytest.raises(LeaseLostError):
        creation_choices(hub, batch, "")


@pytest.mark.parametrize(
    "invalid", [Answer("e3", "create"), Answer("e1", "create", confidence=float("nan"))]
)
def test_injected_jev_cannot_approve_a_misidentified_or_invalid_answer(batch, invalid):
    from memos.project_memory.formation_judge import creation_choices

    backend = Mock()
    backend.answer.return_value = {
        "e1": invalid,
        "e2": Answer("e2", "stage"),
        "e3": Answer("e3", "stage"),
    }
    assert creation_choices(ModelHub(jev=backend), batch, "") is None


@pytest.mark.parametrize(
    ("topics", "minimum"),
    [(0, 0.55), (4, 0.55), (5, 0.55), (10, 0.5625), (15, 0.575), (25, 0.6), (70, 0.6)],
)
def test_only_creation_confidence_ramps_per_episode(batch, topics, minimum):
    from memos.project_memory.formation_judge import creation_choices

    hub = Mock(has_topic_jev=True)
    hub.judge.return_value = {
        "e1": Answer("e1", "create", confidence=minimum),
        "e2": Answer("e2", "create", confidence=minimum - 0.001),
        "e3": Answer("e3", "assign", confidence=0.59),
    }
    assert creation_choices(
        hub, batch, "", topic_counts=dict.fromkeys(("e1", "e2", "e3"), topics)
    ) == {
        "e1": "create",
        "e2": "stage",
        "e3": "stage",
    }
    assert set(hub.judge.call_args.args[1]) == set(batch) | {"rules"}
