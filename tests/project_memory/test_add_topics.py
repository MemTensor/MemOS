"""S3 (TopicStep) on PostgreSQL: assign an Episode to Topics, or stage it."""

from __future__ import annotations

from types import SimpleNamespace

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
from tests.project_memory.helpers import decision_gate, drain, extract_reply, model_hub


add_store = test_add_store.add_store
# The merge asks whether a recalled entry is about the same matter and may be kept; a double
# that answers "no" would turn every restatement into a second conclusion.
_MERGE_SCOPES = frozenset({"dec.relevant", "dec.gate", "dec.same_object",
                           "exp.relevant", "exp.gate"})  # fmt: skip


@pytest.fixture
def space(add_store):
    with add_store.transaction() as cursor:
        cursor.execute("INSERT INTO spaces (id, project_id, space_name) VALUES ('s', 'p', 'S')")
    return "s"


def hub_for(*, cluster=True, assign=None, continues="yes"):
    """Extract one decision per Turn; stage on assignment unless `assign` names a Topic;
    Formation clusters every Episode it sees into one new Topic."""
    hub = model_hub()
    calls = []

    def write(scope, _prompt, inputs):
        calls.append((scope, inputs))
        if scope == "episode.summary" or scope.startswith("episode.extract."):
            message = inputs["episode"][0]
            return extract_reply(
                scope,
                {
                    "episode_summary": "connection pool sizing " + message["content"],
                    "drafts": [
                        {
                            "kind": "decision",
                            "message_id": message["id"],
                            "quote": message["content"],
                            "content": message["content"],
                        }
                    ],
                },
            )
        if scope == "episode.assign":
            if assign is None:
                return {"attachments": []}
            return {"attachments": [{
                "topic_id": assign, "relationship": "same_work",
                "same_deliverable": True, "positive_basis": "same_goal",
                "independently_deliverable": False,
                "affects_existing_decisions": True}]}  # fmt: skip
        if scope == "episode.formation":
            ids = [ep["id"] for ep in inputs["episodes"]] if cluster else []
            clusters = [{"episode_ids": ids, "name": "Connection pool sizing",
                         "deliverable": "connection pool sizing",
                         "independently_deliverable": True,
                         "affects_existing_decisions": False}]  # fmt: skip
            return {"clusters": clusters if cluster else []}
        if scope == "episode.metadata":
            return {"summary": "Connection pool", "description": "Connection pool sizing"}
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write

    def judge(scope, _state, questions):
        # The statements under test are decisions, the staged Episodes are new work worth
        # forming, and everything the merge asks about is about the same work. Every other
        # question stays "no": a "no" on `dec.relevant` would add a second conclusion instead
        # of reaffirming the one already stored.
        if scope == "episode.gate.decision":
            return decision_gate(questions)
        if scope == "episode.boundary":
            return {q: Answer(q, continues) for q in questions}
        if scope == "episode.formation.gate":
            return {q: Answer(q, "yes") for q in questions}
        if scope in _MERGE_SCOPES:
            return {q: Answer(q, "yes") for q in questions}
        return {q: Answer(q, "no") for q in questions}

    hub.judge.side_effect = judge
    hub.calls = calls
    return hub


def _steps(project_db, store, hub, **settings):
    ctx = StepContext(store, hub, **settings)
    return [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx), TopicStep(project_db, ctx)]


def _add(acceptance, task, text, conversation="chat"):
    acceptance.accept(
        SimpleNamespace(task_id=task, user_id="member", space_ids=["s"],
                        session_id=conversation,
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


def test_formation_attaches_new_topics_in_the_space(add_store, project_db, space):
    hub = hub_for()
    acceptance = AddAcceptance(add_store, db=project_db)
    steps = _steps(project_db, add_store, hub, formation_count=2)
    first = _add(acceptance, "t1", "Pool size is 8 connections.", conversation="a")
    drain(project_db, steps)
    second = _add(acceptance, "t2", "Keep the pool at 8 per worker.", conversation="b")
    drain(project_db, steps)
    # The second Episode carries the plan assigning both Episodes to one new Topic.
    (topic,) = add_store.read_topics("s")
    assert (topic["space_id"], topic["topic_name"]) == ("s", "Connection pool sizing")
    carrier = add_store.load_episode(second)
    assert (carrier["stage"], carrier["outcome"], carrier["topic_ids"]) == (
        4,
        "pending",
        [topic["id"]],
    )
    attached = carrier["topic_plan"]
    assert [a["topic"]["id"] for a in attached["assignments"]] == [topic["id"]]
    assert attached["attachment"]["created_topic_ids"] == [topic["id"]]
    assert {episode["id"] for episode in attached["assignments"][0]["episodes"]} == {first, second}
    moved = add_store.load_episode(first)
    # A moved Episode earns its receipt with its entries: the carrier's S4 writes both, so
    # until that commit it stays staged, pointing at the Topic it was moved into.
    assert (moved["outcome"], moved["topic_ids"], moved["staged_status"]) == (
        "staged", [], "moved"
    )  # fmt: skip
    # S3 generated the summary and description into the plan; S4 commits them.
    assert attached["assignments"][0]["metadata"] == {
        "topic_summary": "Connection pool",
        "topic_description": "Connection pool sizing",
    }
    assert topic["topic_summary"] == ""
    assert add_store.read_space("s")["formation_version"] == 1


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
    # The third Episode continues the second; every other question stays "no" (a "yes" on
    # preference would drop the Decision draft as a personal pick), except the decision gate:
    # the statements above are decisions.
    hub.judge.side_effect = lambda scope, state, questions: (
        decision_gate(questions)
        if scope == "episode.gate.decision"
        else {q: Answer(q, "yes" if scope == "episode.boundary" else "no") for q in questions}
    )
    _add(acceptance, "three", "We keep shipping on Friday.")
    drain(project_db, steps)
    # First Episode: nothing before it; second: does not continue; third: continues.
    assert seen[0] is None and seen[1] is None
    assert seen[2]["outcome"] == "staged"


def test_formation_can_repair_duplicate_episode_ids_before_assigning():
    from unittest.mock import Mock

    from memos.project_memory.add_algorithm import _formation_topics

    hub = Mock()
    duplicate = {"episode_ids": ["episode"]}
    hub.write.side_effect = [{"clusters": [duplicate, duplicate]}, {"clusters": []}]
    result = _formation_topics(
        hub,
        [{"id": "episode", "space_id": "space", "episode_summary": "Cache release notes"}],
        {},
        {"id": "space"},
    )
    assert result == []
    assert hub.write.call_count == 2
    assert (
        hub.write.call_args.args[2]["validation_error"]
        == "Formation assigns an Episode more than once"
    )
