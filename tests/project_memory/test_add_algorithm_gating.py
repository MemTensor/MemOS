"""Predecessor gating and the no-evidence stage exit (experiment 8.3, M1/M2)."""

from datetime import datetime, timezone

import pytest

from memos.project_memory import add_algorithm
from memos.project_memory.add_algorithm import (
    organize_episode,
    predecessor_continues,
    recall_candidates,
)


NOW = datetime(2026, 12, 10, tzinfo=timezone.utc)
STRONG = [{"path": "src/cache.py", "status": "unresolved", "change_kind": "modified"}]
MENTION = [{"path": "src/cache.py", "status": "unresolved", "change_kind": "mention"}]


class Writer:
    def __init__(self, outputs):
        self.outputs = iter(outputs)
        self.calls = []

    def write(self, scope, _prompt, inputs):
        self.calls.append((scope, inputs))
        return next(self.outputs)


def topic(tid, **extra):
    return {
        "id": tid,
        "space_id": "space",
        "domain": "project",
        "domain_id": "project",
        "version": 1,
        "topic_name": "Cache rollout",
        "topic_summary": "Deployment plan",
        "topic_description": "",
        **extra,
    }


def episode(eid, **extra):
    return {
        "id": eid,
        "space_id": "space",
        "domains": ["project"],
        "conversation_id": "conversation",
        "episode_summary": "Cache rollout deployment",
        "drafts": [],
        **extra,
    }


def attachment(topic_id, basis="same_goal", **extra):
    return {
        "topic_id": topic_id,
        "relationship": "same_work",
        "same_deliverable": True,
        "positive_basis": basis,
        "independently_deliverable": False,
        "affects_existing_decisions": True,
        **extra,
    }


def plan_for(current, candidates, output):
    return organize_episode(
        Writer([{"attachments": output}]),
        current,
        candidates,
        {},
    )


@pytest.mark.parametrize(
    "kwargs,expected",
    [
        ({"shared_strong": ["path:src/cache.py"]}, True),
        ({"shared_keys": ["symbol:cache.get"]}, True),
        ({"shared_keys": ["api:GET:/cache"]}, True),
        ({"explicit_reference": True}, True),
        ({"shared_keys": ["path:src/cache.py"]}, False),  # a weak mention alone is not evidence
        ({}, False),
    ],
)
def test_predecessor_continues_needs_deliverable_evidence(kwargs, expected):
    assert predecessor_continues(**kwargs) is expected


def test_previous_without_evidence_stays_a_candidate_but_does_not_inherit():
    current = episode("new", previous={"result": {"topic_ids": ["prior"]}})
    candidates = recall_candidates(
        current, [topic("top", topic_name="Unrelated"), topic("prior", topic_name="Unrelated")]
    )
    by_id = {candidate["id"]: candidate for candidate in candidates}
    assert by_id["prior"]["recall"]["previous"] is True
    assert by_id["prior"]["recall"]["inherited"] is False
    assert "conversation" not in by_id["prior"]["recall"]["channels"]


def test_previous_inherits_with_a_shared_strong_anchor():
    current = episode(
        "new",
        previous={"result": {"topic_ids": ["prior"]}},
        anchors=STRONG,
        anchor_keys=["path:src/cache.py"],
    )
    ranked = recall_candidates(
        current,
        [topic("prior", anchors=STRONG, anchor_keys=["path:src/cache.py"])],
    )
    (prior,) = ranked
    assert prior["recall"]["inherited"] is True
    assert prior["recall"]["shared_strong_anchors"] == ["path:src/cache.py"]
    assert {"anchors", "conversation"} <= set(prior["recall"]["channels"])


def test_a_mention_anchor_does_not_establish_inheritance():
    current = episode(
        "new",
        previous={"result": {"topic_ids": ["prior"]}},
        anchors=MENTION,
        anchor_keys=["path:src/cache.py"],
    )
    ranked = recall_candidates(
        current, [topic("prior", anchors=MENTION, anchor_keys=["path:src/cache.py"])]
    )
    assert ranked[0]["recall"]["inherited"] is False


def test_a_sole_lexical_candidate_is_staged_instead_of_force_attached():
    current = episode("new")
    plan = plan_for(current, recall_candidates(current, [topic("top")]), [attachment("top")])
    assert plan["assignments"] == []
    assert plan["staging"]["reason"] == "NO_CONFIRMED_TOPIC"


def test_a_sole_candidate_with_a_declared_deliverable_can_be_attached():
    candidates = recall_candidates(episode("new"), [topic("top", deliverable="Cache rollout")])
    plan = plan_for(episode("new"), candidates, [attachment("top")])
    assert [row["topic"]["id"] for row in plan["assignments"]] == ["top"]


def test_a_sole_candidate_with_a_shared_strong_anchor_can_be_attached():
    current = episode("new", anchors=STRONG, anchor_keys=["path:src/cache.py"])
    candidates = recall_candidates(
        current, [topic("top", anchors=STRONG, anchor_keys=["path:src/cache.py"])]
    )
    plan = plan_for(current, candidates, [attachment("top", basis="shared_anchor")])
    assert [row["topic"]["id"] for row in plan["assignments"]] == ["top"]


def test_default_scope_leaves_multi_candidate_word_overlap_to_the_model():
    current = episode("new")
    candidates = recall_candidates(current, [topic("a"), topic("b")])
    plan = plan_for(current, candidates, [attachment("a")])
    assert [row["topic"]["id"] for row in plan["assignments"]] == ["a"]


def test_wide_mode_stages_a_multi_candidate_set_without_evidence(monkeypatch):
    monkeypatch.setattr(add_algorithm, "_STAGE_NO_EVIDENCE", "all")
    current = episode("new")
    candidates = recall_candidates(current, [topic("a"), topic("b")])
    plan = plan_for(current, candidates, [attachment("a")])
    assert plan["assignments"] == []


def test_rollback_switch_restores_unconditional_predecessor_inheritance(monkeypatch):
    monkeypatch.setattr(add_algorithm, "_GATE_PREDECESSOR", False)
    current = episode("new", previous={"result": {"topic_ids": ["prior"]}})
    ranked = recall_candidates(current, [topic("prior")])
    assert ranked[0]["recall"]["inherited"] is True


def test_pending_topic_cannot_be_inherited_from_failed_s4():
    prior = {"outcome": "failed", "result": {"topic_ids": ["pending"]}}
    candidates = recall_candidates(
        episode("next", previous=prior),
        [topic("pending", created_by_episode_id="prior", committed_at=None)],
        ranked=[(1.0, topic("pending"))],
    )
    assert not candidates
