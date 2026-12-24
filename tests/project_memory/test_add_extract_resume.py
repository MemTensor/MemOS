"""Lease loss at S2 window boundaries, including abrupt process exit."""

import multiprocessing
import os
import threading
import time

from datetime import timedelta
from unittest.mock import patch

import pytest

from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddStage
from memos.project_memory.add_queue import Worker
from memos.project_memory.add_queue.steps import ExtractStep, SegmentStep, StepContext
from memos.project_memory.add_store import PostgresAddStore
from memos.project_memory.judge import Answer
from tests.project_memory import test_add_extract as setup
from tests.project_memory.helpers import drain, extract_reply, model_hub, project_db_on


add_store = setup.add_store
space = setup.space
STAGE = AddStage.EXTRACT
LEASE = timedelta(seconds=60)


def _prepare(store, db, count=1):
    messages = [
        {"role": "user", "message_id": str(i), "content": f"Export {i} shipped. " + "x" * 320}
        for i in range(count)
    ]
    eid = setup._accept(store, db, *messages)
    assert drain(db, [SegmentStep(db, StepContext(store, model_hub()))]) == 1
    return eid


def _step(store, db, before_write=None, budget=230):
    hub = model_hub()

    def write(scope, prompt, inputs):
        if before_write:
            before_write()
        drafts = []
        for row in inputs["episode"]:
            fact = row["content"].split(".")[0] + "."
            drafts.append(
                {"kind": "timeline", "message_id": row["id"], "quote": fact, "content": fact}
            )
        return extract_reply(scope, {"drafts": drafts, "episode_summary": "Export shipped."})

    hub.write.side_effect = write
    hub.judge.side_effect = lambda scope, state, questions: {
        key: Answer(key, "yes" if scope == "episode.gate.timeline" else "no") for key in questions
    }
    return ExtractStep(db, StepContext(store, hub, input_budget=budget))


def _expire(store):
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET lease_until=clock_timestamp()-interval '1 second' WHERE stage=2"
        )


def _child(schema, stop, ready):
    db = project_db_on(os.environ["PG_TEST_DSN"], schema)
    store = PostgresAddStore({"schema_name": schema, "embedding_dimension": 3}, pool=db.pool)
    job = db.claim_job(STAGE, LEASE)

    def pause():
        ready.set()
        time.sleep(60)

    def before_write():
        if stop == 0 or (stop == 1 and store.load_episode(job.episode_id)["drafts"]):
            pause()

    step = _step(store, db, before_write)
    step.run(job)
    pause()


@pytest.mark.parametrize("stop", [0, 1, 2])
def test_process_exit_resumes_at_the_first_unsaved_window(add_store, project_db, space, stop):
    eid = _prepare(add_store, project_db, 2)
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    child = ctx.Process(target=_child, args=(add_store.schema_name, stop, ready))
    child.start()
    try:
        assert ready.wait(25)
        (held,) = project_db.get_task_jobs("task")
        assert held.stage == STAGE
        assert len(held.drafts) == stop
        if stop:
            assert held.organize_result.extract["windows_done"] == stop
        assert project_db.claim_job(STAGE, LEASE) is None
    finally:
        child.terminate()
        child.join(5)
    assert not child.is_alive()
    _expire(add_store)
    step = _step(add_store, project_db)
    assert drain(project_db, [step]) == 1
    assert step.ctx.hub.write.call_count == (2 - stop) * 4
    ep = add_store.load_episode(eid)
    assert ep["stage"] == 3
    assert [d["quote"] for d in ep["drafts"]] == ["Export 0 shipped.", "Export 1 shipped."]
    assert [d["source_refs"][0]["message_id"] for d in ep["drafts"]] == ["0", "1"]


@pytest.mark.parametrize("change", ["none", "budget", "content", "kinds"])
def test_checkpoint_is_bound_to_the_run_inputs(add_store, project_db, space, change, monkeypatch):
    from memos.project_memory import config

    eid = _prepare(add_store, project_db)
    old = project_db.claim_job(STAGE, LEASE)
    original = _step(add_store, project_db)
    original.run(old)
    assert original.ctx.hub.write.call_count == 4
    _expire(add_store)
    if change == "content":
        with add_store.transaction() as cur:
            cur.execute("UPDATE messages SET content=replace(content,'Export','Import')")
    if change == "kinds":
        monkeypatch.setattr(config, "ENTRY_TYPES", frozenset({"timeline"}))
    step = _step(add_store, project_db, budget=300 if change == "budget" else 230)
    assert drain(project_db, [step]) == 1
    assert (
        step.ctx.hub.write.call_count == {"none": 0, "budget": 4, "content": 4, "kinds": 2}[change]
    )
    (draft,) = add_store.load_episode(eid)["drafts"]
    assert draft["quote"] == ("Import 0 shipped." if change == "content" else "Export 0 shipped.")


def test_expired_worker_cannot_overwrite_checkpoint_or_renew(add_store, project_db, space):
    _prepare(add_store, project_db)
    old = project_db.claim_job(STAGE, LEASE)
    _expire(add_store)
    current = project_db.claim_job(STAGE, LEASE)
    _step(add_store, project_db).run(current)
    (before,) = project_db.get_task_jobs("task")
    with pytest.raises(LeaseLostError):
        _step(add_store, project_db, budget=350).run(old)
    with pytest.raises(LeaseLostError):
        project_db.renew_extract_job(old, LEASE)
    assert project_db.get_task_jobs("task") == [before]


def test_s2_consecutive_lease_expirations_are_bounded(add_store, project_db, space):
    _prepare(add_store, project_db)
    for _ in range(3):
        assert project_db.claim_job(STAGE, LEASE)
        _expire(add_store)
    assert project_db.claim_job(STAGE, LEASE).organize_result.s2_expirations == 3
    _expire(add_store)
    with add_store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET organize_result=jsonb_set(organize_result,'{retry_clock,until}','0')"
        )
    assert project_db.claim_job(STAGE, LEASE) is None
    (job,) = project_db.get_task_jobs("task")
    assert job.stage == AddStage.FAILED and job.failed_stage == STAGE
    assert job.error.reason == "ADD_STAGE_TIMEOUT" and job.attempt == 0
    from memos.project_memory.add_queue.recovery import AddRecovery

    recovery = AddRecovery(add_store)
    version = recovery.inspect("s", job.episode_id)["version"]
    assert recovery.replay("s", job.episode_id, version)
    assert drain(project_db, [_step(add_store, project_db)]) == 1
    assert project_db.get_task_jobs("task")[0].stage == 3


def test_long_window_renews_its_lease(add_store, project_db, space):
    _prepare(add_store, project_db)
    lease = timedelta(seconds=0.3)
    job = project_db.claim_job(STAGE, lease)
    step = _step(add_store, project_db, lambda: time.sleep(0.45))
    with patch.object(project_db, "renew_extract_job", wraps=project_db.renew_extract_job) as renew:
        Worker(project_db, step, 1, lease).run_job(job)
        assert renew.call_count >= 2
    assert project_db.get_task_jobs("task")[0].stage == 3


def test_s2_deadline_cancels_late_checkpoint(add_store, project_db, space, monkeypatch):
    from memos.project_memory import entry_budget

    _prepare(add_store, project_db)
    job = project_db.claim_job(STAGE, LEASE)
    monkeypatch.setattr(entry_budget, "MAX_SECONDS", 0.15)
    release, finished = threading.Event(), threading.Event()
    step = _step(add_store, project_db, lambda: release.wait(4))
    run = step.run

    def wait_for_late_worker(job):
        try:
            return run(job)
        finally:
            finished.set()

    step.run = wait_for_late_worker
    try:
        Worker(project_db, step, 1, LEASE).run_job(job)
        (before,) = project_db.get_task_jobs("task")
        assert before.error.type == "TimeoutError"
        assert before.stage == STAGE and before.attempt == 1 and not before.lease_token
    finally:
        release.set()
    assert finished.wait(5)
    assert project_db.get_task_jobs("task") == [before]


def test_only_complete_windows_are_persisted_and_recovery_publishes_once(
    add_store, project_db, space
):
    from tests.project_memory import test_add_runtime as pipeline

    _prepare(add_store, project_db, 2)
    owner = project_db.claim_job(STAGE, LEASE)
    original = _step(add_store, project_db)
    with patch.object(original, "_checkpoint", wraps=original._checkpoint) as saved:
        original.run(owner)
        assert saved.call_count == 2
    assert original.ctx.hub.write.call_count == 8
    _expire(add_store)
    replacement = _step(add_store, project_db)
    runtime = pipeline._runtime(add_store, project_db, pipeline._staging_hub(), formation_count=1)
    assert drain(project_db, [replacement, *runtime.steps[2:]]) == 3
    assert replacement.ctx.hub.write.call_count == 0
    runtime.flush("s")
    runtime.flush("s")
    (topic,) = add_store.read_topics("s")
    assert [item["content"] for item in topic["timeline"]] == [
        "Export 0 shipped.",
        "Export 1 shipped.",
    ]
    assert [item["source_refs"] for item in topic["timeline"]] == [
        draft.source_refs for draft in owner.drafts
    ]
    (job,) = project_db.get_task_jobs("task")
    assert job.stage == AddStage.DONE
    assert sum(event.event == "finished" for event in job.stage_events) == 1


@pytest.mark.parametrize("change", ["none", "content", "budget"])
def test_vector_retry_after_worker_replacement_revalidates_final_drafts(
    add_store, project_db, space, change
):
    from dataclasses import replace
    from unittest.mock import Mock

    eid = _prepare(add_store, project_db)
    first = _step(add_store, project_db)
    first.ctx = replace(first.ctx, embedder=Mock(side_effect=ConnectionError()))
    Worker(project_db, first, 1, LEASE).run_job(project_db.claim_job(STAGE, LEASE))
    (waiting,) = project_db.get_task_jobs("task")
    assert waiting.stage == STAGE and waiting.attempt == 1
    assert waiting.organize_result.extract["embedding"]["status"] == "failed"
    (verified,) = waiting.drafts
    assert verified.source_refs
    assert not add_store.load_episode(eid)["episode_summary"]

    if change == "content":
        with add_store.transaction() as cur:
            cur.execute("UPDATE messages SET content=replace(content,'Export','Import')")
    replacement = _step(add_store, project_db, budget=300 if change == "budget" else 230)
    replacement.ctx = replace(replacement.ctx, embedder=Mock(return_value=[[0, 1, 0]]))
    assert drain(project_db, [replacement]) == 1
    assert replacement.ctx.hub.write.call_count == (0 if change == "none" else 4)
    (draft,) = add_store.load_episode(eid)["drafts"]
    if change == "none":
        assert draft == verified.model_dump(mode="json")
        assert not replacement.ctx.hub.judge.called
    assert draft["quote"] == ("Import 0 shipped." if change == "content" else "Export 0 shipped.")
