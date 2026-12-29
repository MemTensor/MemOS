"""Message redelivery across Add tasks with real queue and PostgreSQL writes."""

from types import SimpleNamespace

import pytest

from memos.project_memory.store import RetrievalStore, Scope
from tests.project_memory import test_add_runtime as queue
from tests.project_memory.helpers import status_reply


store = queue.store
add_store = queue.add_store
RULE = "Set the connection pool size to 8."
OBJECTION = "Set the connection pool size to 16."


def _runtime(store, project_db):
    hub = queue._staging_hub()
    write = hub.write.side_effect
    judgments = []

    def decide(scope, prompt, inputs):
        if scope == "dec.status":
            judgments.extend(inputs["new_decisions"])
            return status_reply(inputs, "conflict")
        return write(scope, prompt, inputs)

    hub.write.side_effect = decide
    return queue._runtime(store, project_db, hub), judgments


def _send(runtime, user="bob", mid="proposal", text=OBJECTION, session="chat"):
    task = runtime.accept(
        SimpleNamespace(
            user_id=user,
            session_id=session,
            space_ids=["test"],
            messages=[{"message_id": mid, "role": "user", "content": text}],
        )
    )["task_id"]
    runtime.acceptance.close_open("test")
    queue._drain(runtime)
    return task


def _parent(store):
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT id FROM project_entries WHERE entry_type='decision' AND status=0")
        (parent,) = cur.fetchall()
        return parent["id"]


@pytest.mark.parametrize("limit", [0, 1])
@pytest.mark.parametrize("publish", [False, True])
def test_completed_objection_redelivery_keeps_one_conflict(
    store, project_db, monkeypatch, limit, publish
):
    runtime, judgments = _runtime(store, project_db)
    _send(runtime, "alice", "rule", RULE)
    first = _send(runtime)
    if publish:
        assert runtime.flush("test")["formation"]["ran"]
        assert runtime.status(first, "bob")["status"] == "completed"
    parent = _parent(store)
    before = project_db.get_entry(parent)
    (original,) = before.conflicts
    # A family of two cannot fit a recall budget of one.
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", str(limit))
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", str(publish))
    retry = _send(runtime)
    assert retry != first
    after = project_db.get_entry(parent)
    assert [c.id for c in after.conflicts] == [original.id]
    assert after.version == before.version
    assert len(judgments) == 2
    assert runtime.flush("test")["formation"]["ran"]
    detail = RetrievalStore(project_db).get(Scope(None, ("test",)), parent)
    (conflict,) = detail["conflicts"]
    assert conflict["user_ids"] == ["bob"]
    assert conflict["sources"][0]["message_id"] == "proposal"
    assert len(judgments) == 2
    (topic,) = store.read_topics("test")
    for task in (first, retry):
        status = runtime.status(task, "bob")
        assert status["status"] == "completed"
        assert status["memory_views"]["project"]["memory_ids"] == [topic["id"]]


@pytest.mark.parametrize(
    "change",
    [
        {"user": "carol"},
        {"mid": "another"},
        {"session": "another"},
        {"text": "Set the connection pool size to 32."},
    ],
)
def test_independent_objections_still_reach_the_judge(store, project_db, change):
    runtime, judgments = _runtime(store, project_db)
    _send(runtime, "alice", "rule", RULE)
    _send(runtime)
    _send(runtime, **change)
    assert len(judgments) == 3
    assert len(project_db.get_entry(_parent(store)).conflicts) == 2


def test_one_source_can_have_multiple_rules_and_objects():
    from memos.project_memory.decision_join import objection_replays

    primary = {
        "conversation_id": "session",
        "message_id": "proposal",
        "user_ids": ["bob"],
        "quote": "Set the read and write pools to 16. Use separate pools.",
    }
    extra = {"sources": [primary], "subject": "read pool"}
    old = {"id": "first", "status": 2, "extra": extra, "content": OBJECTION}
    pending = {
        "retry": {**old, "id": "retry"},
        "other": {**old, "extra": {**extra, "subject": "write pool"}},
        "second": {**old, "content": "Use separate pools."},
    }
    assert objection_replays(pending, [old]) == {"retry": "first"}


def test_settlement_invalidates_planned_redelivery(store, project_db):
    from unittest.mock import Mock

    from memos.project_memory.add_merge import prepare_merge
    from memos.project_memory.entry_groups import refresh_candidates
    from tests.project_memory.test_decision_status import commit

    runtime, _ = _runtime(store, project_db)
    _send(runtime, "alice", "rule", RULE)
    _send(runtime)
    retry = _send(runtime)
    ep = next(e for e in store.read_staged("test") if retry in e["task_ids"])
    plan = {
        "space_id": "test",
        "episode_id": ep["id"],
        "staging": {"reason": "unfiled"},
        "staging_episode": ep,
        "staged_updates": [],
        "assignments": [],
        "formation": None,
        "warnings": [],
    }
    changes = prepare_merge(Mock(), plan, store=store)
    refresh_candidates(store, changes)
    parent = project_db.get_entry(_parent(store))
    (original,) = parent.conflicts
    assert list(changes["decision_batch"]["joined_replays"].values()) == [original.id]
    project_db.update_decision(parent.id, parent.update_time, "Use 12 connections.")
    result = commit(store, changes)
    assert not result.get("entries_failed")
    assert not next(iter(changes["draft_entries"].values()))["entries"]
    assert not project_db.get_entry(parent.id).conflicts
