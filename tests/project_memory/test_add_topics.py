"""S3 (TopicStep) on PostgreSQL: assign an Episode to Topics, or stage it."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_queue.steps import (
    ExtractStep,
    SegmentStep,
    StepContext,
    TopicStep,
)
from memos.project_memory.judge import Answer
from tests.project_memory import test_add_store
from tests.project_memory.helpers import drain


add_store = test_add_store.add_store


@pytest.fixture
def space(add_store):
    with add_store.transaction() as cursor:
        cursor.execute("INSERT INTO spaces (id, project_id, space_name) VALUES ('s', 'p', 'S')")
    return "s"


def hub_for(*, cluster=True, assign=None, continues="yes"):
    """Extract one decision per Turn; stage on assignment unless `assign` names a Topic;
    Formation clusters every Episode it sees into one new Topic."""
    hub = Mock()
    calls = []

    def write(scope, _prompt, inputs):
        calls.append((scope, inputs))
        if scope == "episode.extract":
            message = inputs["episode"][0]
            return {
                "episode_summary": "connection pool sizing " + message["content"],
                "drafts": [
                    {
                        "kind": "decision",
                        "message_id": message["id"],
                        "quote": message["content"],
                        "content": message["content"],
                    }
                ],
            }
        if scope == "episode.assign":
            if assign is None:
                return {"action": "stage"}
            return {"action": "attach", "topic_id": assign, "relationship": "same_work",
                    "same_deliverable": True, "positive_basis": "same_goal",
                    "independently_deliverable": False,
                    "affects_existing_decisions": True}  # fmt: skip
        if scope == "episode.formation":
            ids = [ep["id"] for ep in inputs["episodes"]] if cluster else []
            clusters = [{"episode_ids": ids, "name": "Connection pool sizing",
                         "deliverable": "connection pool sizing",
                         "independently_deliverable": True,
                         "affects_existing_decisions": False}]  # fmt: skip
            return {"clusters": clusters if cluster else []}
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write
    hub.judge.side_effect = lambda scope, state, questions: {
        q: Answer(q, continues if scope == "episode.boundary" else "no") for q in questions
    }
    hub.calls = calls
    return hub


def _steps(project_db, store, hub, **settings):
    ctx = StepContext(store, hub, **settings)
    return [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx), TopicStep(project_db, ctx)]


def _add(acceptance, task, text, conversation="chat"):
    acceptance.accept(
        SimpleNamespace(task_id=task, user_id="member", space_ids=["s"],
                        conversation_id=conversation,
                        messages=[{"message_id": task, "role": "user", "content": text}])
    )  # fmt: skip
    (episode_id,) = acceptance.close_open("s")
    return episode_id


def test_an_unassigned_episode_is_staged(add_store, project_db, space):
    hub = hub_for()
    acceptance = AddAcceptance(add_store, db=project_db)
    episode_id = _add(acceptance, "t1", "Pool size is 8 connections.")
    drain(project_db, _steps(project_db, add_store, hub))
    episode = add_store.load_episode(episode_id)
    assert (episode["stage"], episode["outcome"], episode["topic_ids"]) == (5, "staged", [])
    assert episode["staged_status"] == "active" and episode["staged_reason"]
    assert episode["result"]["outcome"] == "staged"
    assert [row["id"] for row in add_store.read_staged("s")] == [episode_id]
    assert not add_store.read_topics("s")
    assert acceptance.status("t1", "member")["status"] == "completed"


def test_formation_attaches_new_topics_under_a_default_domain(add_store, project_db, space):
    hub = hub_for()
    wake = Mock()
    acceptance = AddAcceptance(add_store, db=project_db)
    steps = _steps(project_db, add_store, hub, formation_count=2, wake_metadata=wake)
    first = _add(acceptance, "t1", "Pool size is 8 connections.", conversation="a")
    drain(project_db, steps)
    second = _add(acceptance, "t2", "Keep the pool at 8 per worker.", conversation="b")
    drain(project_db, steps)
    # The second Episode carries Formation: both go to one new Topic in stage 3.
    (topic,) = add_store.read_topics("s")
    assert (topic["domain"], topic["topic_name"]) == ("default", "Connection pool sizing")
    assert [d.domain for d in project_db.list_domains("s")] == ["default"]
    carrier = add_store.load_episode(second)
    assert (carrier["stage"], carrier["outcome"], carrier["topic_id"]) == (
        4,
        "pending",
        topic["id"],
    )
    attached = carrier["attached_plan"]
    assert [a["topic"]["id"] for a in attached["assignments"]] == [topic["id"]]
    assert attached["attachment"]["created_topic_ids"] == [topic["id"]]
    moved = add_store.load_episode(first)
    assert (moved["outcome"], moved["topic_id"], moved["staged_status"]) == (
        "committed", topic["id"], "moved"
    )  # fmt: skip
    assert set(topic["extra"]["metadata_pending"]) == {first, second}
    wake.assert_called()
    assert add_store.read_space("s")["formation_version"] == 1


def test_new_topics_take_the_earliest_registered_domain(add_store, project_db, space):
    with add_store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO domains (id, space_id, domain, create_time)
               VALUES ('late', 's', 'ops', now()), ('early', 's', 'dev', now() - interval '1 day')"""
        )
    acceptance = AddAcceptance(add_store, db=project_db)
    _add(acceptance, "t1", "Pool size is 8 connections.")
    drain(project_db, _steps(project_db, add_store, hub_for(), formation_count=1))
    (topic,) = add_store.read_topics("s")
    assert (topic["domain_id"], topic["domain"]) == ("early", "dev")


def test_a_switch_drops_the_previous_topic_from_recall(add_store, project_db, space, monkeypatch):
    from memos.project_memory.add_queue.steps import topics

    seen = []

    def recall(episode, topics, ranked=None, **kwargs):
        seen.append(episode.get("previous"))
        return []

    monkeypatch.setattr(topics, "recall_candidates", recall)
    hub = hub_for(continues="no")
    acceptance = AddAcceptance(add_store, db=project_db)
    steps = _steps(project_db, add_store, hub)
    _add(acceptance, "one", "We use the old API.")
    drain(project_db, steps)
    _add(acceptance, "two", "We ship on Friday.")
    drain(project_db, steps)
    hub.judge.side_effect = lambda scope, state, questions: {q: Answer(q, "yes") for q in questions}
    _add(acceptance, "three", "We keep shipping on Friday.")
    drain(project_db, steps)
    # First Episode: nothing before it; second: does not continue; third: continues.
    assert seen[0] is None and seen[1] is None
    assert seen[2]["outcome"] == "staged"
