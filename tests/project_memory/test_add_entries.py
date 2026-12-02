"""S4 (EntryStep) on PostgreSQL, and the four steps end to end."""

from __future__ import annotations

from unittest.mock import Mock

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_queue.steps import (
    EntryStep,
    ExtractStep,
    SegmentStep,
    StepContext,
    TopicStep,
)
from memos.project_memory.add_queue.steps import entries as entries_module
from tests.project_memory import test_add_store, test_add_topics
from tests.project_memory.helpers import drain
from tests.project_memory.test_add_topics import _add, hub_for


add_store = test_add_store.add_store
space = test_add_topics.space


def _all_steps(project_db, store, hub, **settings):
    ctx = StepContext(store, hub, **settings)
    return [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx),
            TopicStep(project_db, ctx), EntryStep(project_db, ctx)]  # fmt: skip


def _merge_hub(**kwargs):
    hub = hub_for(**kwargs)
    write = hub.write.side_effect

    def merge(scope, prompt, inputs):
        if scope == "dec.update":
            return {
                "results": [
                    {"n": row["n"], "decision_id": None, "same_as": None, "action": "add"}
                    for row in inputs["new"]
                ]
            }
        return write(scope, prompt, inputs)

    hub.write.side_effect = merge
    return hub


def test_formation_episodes_commit_their_entries_and_receipts(add_store, project_db, space):
    hub = _merge_hub()
    embed = Mock(side_effect=lambda texts: [[1, 0, 0] for _ in texts])
    acceptance = AddAcceptance(add_store, db=project_db)
    steps = _all_steps(project_db, add_store, hub, formation_count=2, embedder=embed,
                       embedding_model_id="m")  # fmt: skip
    first = _add(acceptance, "t1", "Pool size is 8 connections.", conversation="a")
    drain(project_db, steps)
    assert acceptance.status("t1", "member")["status"] == "completed"  # staged for now
    second = _add(acceptance, "t2", "Keep the pool at 8 per worker.", conversation="b")
    drain(project_db, steps)

    (topic,) = add_store.read_topics("s")
    assert sorted(d["content"] for d in topic["decisions"]) == [
        "Keep the pool at 8 per worker.",
        "Pool size is 8 connections.",
    ]
    assert topic["embedding_model_id"] == "m"
    carrier = add_store.load_episode(second)
    assert (carrier["stage"], carrier["outcome"], carrier["topic_ids"]) == (
        5, "committed", [topic["id"]]
    )  # fmt: skip
    assert carrier["attached_plan"] is None and carrier["commit_key"].startswith(f"{second}:")
    # The Episode Formation moved gets the Topic as its receipt with the entries.
    moved = add_store.load_episode(first)
    assert (moved["stage"], moved["outcome"], moved["topic_ids"]) == (5, "committed", [topic["id"]])
    for task in ("t1", "t2"):
        status = acceptance.status(task, "member")
        assert status["status"] == "completed"
        assert status["memory_views"]["project"]["memory_ids"] == [topic["id"]]
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT event, stage, detail->>'outcome' AS outcome FROM add_episode_events
               WHERE episode_id = %s AND event IN ('claimed', 'finished') ORDER BY at, id""",
            (second,),
        )
        assert [(r["event"], r["stage"], r["outcome"]) for r in cursor.fetchall()] == [
            ("claimed", "segment", None),
            ("claimed", "extract", None),
            ("claimed", "organize_topics", None),
            ("claimed", "organize_entries", None),
            ("finished", "done", "committed"),
        ]


def test_a_concurrent_topic_change_is_merged_again(add_store, project_db, space, monkeypatch):
    hub = _merge_hub()
    acceptance = AddAcceptance(add_store, db=project_db)
    steps = _all_steps(project_db, add_store, hub, formation_count=1)
    work = entries_module.EntryStep.work
    runs = []

    def racing_work(self, job):
        result = work(self, job)
        runs.append(job.attempt)
        if len(runs) == 1:
            # Another Episode's commit lands on the Topic between the read and the write.
            with add_store.transaction() as cursor:
                cursor.execute("UPDATE topics SET version = version + 1")
        return result

    monkeypatch.setattr(entries_module.EntryStep, "work", racing_work)
    episode_id = _add(acceptance, "t1", "Pool size is 8 connections.")
    drain(project_db, steps)
    assert runs == [0, 1]  # the conflict failed the first try; the retry merged again
    episode = add_store.load_episode(episode_id)
    assert (episode["stage"], episode["outcome"], episode["attempt"]) == (5, "committed", 0)
    (topic,) = add_store.read_topics("s")
    assert [d["content"] for d in topic["decisions"]] == ["Pool size is 8 connections."]


def test_a_deleted_topic_ends_the_job_failed_at_once(add_store, project_db, space):
    hub = _merge_hub()
    acceptance = AddAcceptance(add_store, db=project_db)
    ctx = StepContext(add_store, hub, formation_count=1)
    episode_id = _add(acceptance, "t1", "Pool size is 8 connections.")
    drain(project_db, [SegmentStep(project_db, ctx), ExtractStep(project_db, ctx),
                       TopicStep(project_db, ctx)])  # fmt: skip
    assert add_store.load_episode(episode_id)["stage"] == 4
    with add_store.transaction() as cursor:
        cursor.execute("DELETE FROM topics")
    assert drain(project_db, [EntryStep(project_db, ctx)]) == 1
    episode = add_store.load_episode(episode_id)
    assert (episode["stage"], episode["outcome"]) == (5, "failed")
    assert episode["error"]["reason"] == "SPACE_CLEARED"
    status = acceptance.status("t1", "member")
    assert status["status"] == "failed"
    assert status["memory_views"]["project"]["error"]["reason"] == "SPACE_CLEARED"
