"""Real queue gates, failed predecessor decisions and guarded operator replay."""

import time

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest

from memos.project_dbs import sql
from memos.project_dbs.item import AddStage
from memos.project_memory.add_queue import Worker
from memos.project_memory.add_runtime import EpisodeAddRuntime
from memos.project_memory.add_view import RelationalProjectView
from tests.project_memory import test_add_runtime as pipeline


store = pipeline.store
add_store = pipeline.add_store
LEASE = timedelta(minutes=1)


def _submit(runtime, task, conversation="chat"):
    runtime.accept(
        SimpleNamespace(
            task_id=task,
            user_id="member",
            session_id=conversation,
            space_ids=["test"],
            messages=[{"role": "user", "message_id": task, "content": f"Use {task} connections."}],
        )
    )
    (eid,) = runtime.acceptance.close_open("test", conversation)
    return eid


def _failed(runtime, stage, reason="MODEL_CALL_FAILED"):
    eid = _submit(runtime, "eight")
    for step in runtime.steps[: stage - 1]:
        Worker(runtime.db, step, 1, LEASE).run_job(runtime.db.claim_job(step.stage, LEASE))
    for _ in range(3):
        job = runtime.db.claim_job(AddStage(stage), LEASE)
        assert job.episode_id == eid
        runtime.db.fail_job(job, {"reason": reason})
    return eid


@pytest.mark.parametrize("stage", [1, 2, 3, 4])
def test_replay_releases_waiting_conversation_in_order(store, project_db, stage):
    runtime = pipeline._runtime(store, project_db, pipeline._staging_hub())
    first = _failed(runtime, stage)
    second = _submit(runtime, "nine")
    _submit(runtime, "ten", "independent")
    pipeline._drain(runtime)
    assert pipeline._drain(runtime) == 0
    # Check the queue gate separately from the still-pending Formation.
    assert project_db.get_task_jobs("ten")[0].stage == AddStage.DONE
    assert (project_db.get_task_jobs("nine")[0].stage == AddStage.DONE) == (stage == 4)
    recovery = runtime.recovery
    if stage == 4:
        assert not recovery.blocked()
    else:
        (block,) = recovery.blocked()
        assert block["failed_stage"] == stage and block["blocker_id"] == first
        assert block["affected_tasks"] == 1 and block["blocked_since"]
        assert recovery.inspect("test", second)["state"] == "blocked"
        assert recovery.inspect("test", second)["blocker_id"] == first
    failed = recovery.inspect("test", first)
    assert failed["reason"] == "MODEL_CALL_FAILED"
    version = failed["version"]
    with ThreadPoolExecutor(2) as pool:
        assert sorted(pool.map(lambda _: recovery.replay("test", first, version), range(2))) == [
            False,
            True,
        ]
    assert store.load_episode(first)["stage"] == stage
    _submit(runtime, "eleven")
    pipeline._drain(runtime)
    assert not recovery.blocked()
    assert not recovery.replay("test", first, version)
    for task in ("eight", "nine", "ten", "eleven"):
        assert project_db.get_task_jobs(task)[0].stage == AddStage.DONE
        assert runtime.status(task, "member")["status"] == "running"
    (job,) = project_db.get_task_jobs("eight")
    assert sum(e.event == "replayed" for e in job.stage_events) == 1
    assert len(store.read_staged("test")) == 4


def test_replay_requires_unchanged_input_and_no_receipt(store, project_db):
    runtime = pipeline._runtime(store, project_db, pipeline._staging_hub())
    first = _failed(runtime, 1)
    _submit(runtime, "nine")
    _submit(runtime, "ten")
    recovery = runtime.recovery
    assert recovery.blocked()[0]["affected_tasks"] == 2
    version = recovery.inspect("test", first)["version"]
    assert not recovery.replay("other", first, version)
    with store.transaction() as cur:
        cur.execute("UPDATE messages SET content='Changed' WHERE message_id='eight'")
    assert not recovery.replay("test", first, version)
    with store.transaction() as cur:
        cur.execute(
            """UPDATE add_jobs SET organize_result=organize_result ||
                     '{"receipt":{"commit_key":"old"}}' WHERE episode_id=%s""",
            (first,),
        )
    assert not recovery.inspect("test", first)["version"]
    assert store.load_episode(first)["stage"] == 6


@pytest.mark.parametrize("reason", ["SPACE_CLEARED", "INVALID_EVIDENCE", "UNKNOWN"])
def test_operator_cannot_bypass_terminal_failures(store, project_db, reason):
    runtime = pipeline._runtime(store, project_db, pipeline._staging_hub())
    first = _failed(runtime, 1, reason)
    assert not runtime.recovery.inspect("test", first)["version"]
    assert not runtime.recovery.replay("test", first, "")
    assert store.load_episode(first)["stage"] == 6


def test_inspection_distinguishes_lease_and_retry_waits(store, project_db):
    runtime = pipeline._runtime(store, project_db, pipeline._staging_hub())
    eid = _submit(runtime, "eight")

    def state():
        return runtime.recovery.inspect("test", eid)["state"]

    assert state() == "ready"
    job = project_db.claim_job(AddStage.SEGMENT, LEASE)
    assert state() == "running"
    project_db.retry_job(job, LEASE, None, count_attempt=False)
    assert state() == "retry_wait"
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET next_retry_time=NULL, lease_until=now()-interval '1 second'"
        )
    assert state() == "lease_expired"


def test_new_failure_requires_fresh_inspection_and_clear_forbids_replay(store, project_db):
    runtime = pipeline._runtime(store, project_db, pipeline._staging_hub())
    first = _failed(runtime, 1)
    recovery = runtime.recovery
    version = recovery.inspect("test", first)["version"]
    assert recovery.replay("test", first, version)
    for _ in range(3):
        project_db.fail_job(project_db.claim_job(AddStage.SEGMENT, LEASE), {"type": "ModelError"})
    assert not recovery.replay("test", first, version)
    current = recovery.inspect("test", first)["version"]
    assert current
    with store.transaction() as cur:
        cur.execute("UPDATE spaces SET clear_time=clock_timestamp() WHERE id='test'")
    assert not recovery.replay("test", first, current)
    assert not recovery.inspect("test", first)["version"]


@pytest.mark.parametrize("offset", [-60, 60])
def test_acceptance_uses_database_clock_across_clear(store, project_db, offset):
    project_db.clear_space("test")
    cleared = store.read_space("test")["cleared_at"]
    runtime = EpisodeAddRuntime(
        store,
        pipeline._staging_hub(),
        project_db,
        clock=lambda: cleared + timedelta(seconds=offset),
    )
    eid = _failed(runtime, 1)
    recovery = runtime.recovery
    version = recovery.inspect("test", eid)["version"]
    assert version
    assert recovery.replay("test", eid, version)
    pipeline._drain(runtime)

    (job,) = project_db.get_task_jobs("eight")
    assert job.stage == AddStage.DONE
    assert runtime.status("eight", "member")["status"] == "running"
    project_db.clear_space("test")
    assert cleared < job.accept_time < store.read_space("test")["cleared_at"]
    assert recovery.inspect("test", eid) is None


def test_clear_blocks_legacy_failure_with_fast_acceptance_clock(store, project_db):
    runtime = pipeline._runtime(store, project_db, pipeline._staging_hub())
    # Older runtimes supplied their application clock even for the persisted acceptance time.
    ahead = store.read_space("test")["commit_clock"] + timedelta(minutes=1)
    runtime.acceptance.clock = lambda: ahead
    eid = _failed(runtime, 1)
    recovery = runtime.recovery
    version = recovery.inspect("test", eid)["version"]
    assert version
    with store.transaction() as cur:
        cur.execute("UPDATE spaces SET clear_time=clock_timestamp() WHERE id='test'")
    assert not recovery.replay("test", eid, version)
    assert recovery.inspect("test", eid)["version"] is None


def test_topic_clear_covers_legacy_job_failing_while_clear_waits(store, project_db):
    runtime = pipeline._runtime(store, project_db, pipeline._staging_hub())
    ahead = store.read_space("test")["commit_clock"] + timedelta(minutes=1)
    runtime.acceptance.clock = lambda: ahead
    eid = _submit(runtime, "eight")
    view = RelationalProjectView(store)
    with ThreadPoolExecutor(1) as pool:
        with store.transaction() as cur:
            # An in-flight acceptance holds this Space lock until commit.
            cur.execute(sql.LOCK_ACCEPTANCE_SPACES, (["test"],))
            clear = pool.submit(view.clear_space_topics, "test")
            deadline = time.monotonic() + 5
            while True:
                cur.execute(
                    "SELECT 1 FROM pg_locks WHERE NOT granted "
                    "AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"
                )
                if cur.fetchone():
                    break
                assert time.monotonic() < deadline, "clear did not wait for the Space"
                time.sleep(0.01)
            for _ in range(3):
                job = project_db.claim_job(AddStage.SEGMENT, LEASE)
                project_db.fail_job(job, {"type": "ModelError"})
            assert runtime.recovery.inspect("test", eid)["version"]
        clear.result(timeout=5)
    assert runtime.recovery.inspect("test", eid)["version"] is None
