"""A saturated Add pool must not turn a valid modification into a failed job."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest.mock import Mock

import pytest

from memos.project_dbs.item import AddStage
from memos.project_memory.add_queue import Worker
from memos.project_memory.add_store import PostgresAddStore
from tests.project_memory import test_add_logging as log
from tests.project_memory import test_committed_retrieval as fixture
from tests.project_memory import test_s4_formation_conflicts as formation
from tests.project_memory.test_add_runtime import _runtime
from tests.project_memory.test_decision_s4_targets import create
from tests.project_memory.test_s4_burst import enqueue


setup = fixture.setup
job, worker, events = log.job, log.worker, log.events
store, add_store, pending = formation.store, formation.add_store, formation.pending


@pytest.mark.parametrize("when", ["prepare", "commit"])
def test_real_full_pool_waits_through_short_timeouts_and_publishes_once(setup, monkeypatch, when):
    base, _, _, _, space, db = setup
    shared = PostgresAddStore(
        {"schema_name": base.schema_name, "embedding_dimension": 3}, pool=db.pool
    )
    hub = Mock()
    hub.judge.return_value = {}
    hub.write.side_effect = lambda scope, prompt, inputs, **kw: {
        "actions": create([], inputs["new_decisions"][0]["id"])
    }
    step = _runtime(shared, db, hub).steps[-1]
    enqueue(shared, space, "decision", 0)
    lease = timedelta(minutes=5)
    job = db.claim_job(step.stage, lease)
    held = []
    saturated = Event()

    def occupy():
        for _ in range(db.pool.maxconn):
            held.append(db.pool.getconn())
        monkeypatch.setattr(db.pool, "_wait_timeout", 0.025)
        saturated.set()

    original = step.run

    def run(job):
        if when == "prepare":
            occupy()
        result = original(job)
        if when == "commit":
            occupy()
        return result

    run_once = Mock(side_effect=run)
    monkeypatch.setattr(step, "run", run_once)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(Worker(db, step, 1, lease).run_job, job)
        try:
            assert saturated.wait(timeout=4)
            # Hold the pool for more than six ordinary checkout timeouts.
            assert not future.done()
            with pytest.raises(TimeoutError):
                future.result(timeout=0.16)
        finally:
            for connection in held:
                db.pool.putconn(connection)
        future.result(timeout=5)
    run_once.assert_called_once()
    with shared.transaction() as cur:
        cur.execute(
            "SELECT stage,attempt,error,stage_events FROM add_jobs WHERE episode_id=%s",
            (job.episode_id,),
        )
        row = cur.fetchone()
        assert row["stage"] == 5 and row["attempt"] == 0 and row["error"] is None
        assert [e["event"] for e in row["stage_events"]].count("claimed") == 1
        assert not any(e.get("detail", {}).get("reason") for e in row["stage_events"])
        cur.execute("SELECT count(*) AS writes FROM project_entries WHERE entry_type='decision'")
        assert cur.fetchone()["writes"] == 1


def test_compatibility_pool_retries_only_checkout_before_opening_transaction(setup, monkeypatch):
    driver = pytest.importorskip("psycopg2.pool")
    base, _, _, _, space, db = setup
    shared = PostgresAddStore(
        {"schema_name": base.schema_name, "embedding_dimension": 3}, pool=db.pool
    )
    enqueue(shared, space, "decision", 0)
    lease = timedelta(minutes=5)
    job = db.claim_job(AddStage.ORGANIZE_ENTRIES, lease)
    real = db.pool.getconn
    calls = []

    def busy():
        calls.append(1)
        if len(calls) <= 3:
            raise driver.PoolError("connection pool exhausted")
        return real()

    legacy = Mock(wraps=db.pool)
    legacy.getconn.side_effect = busy
    monkeypatch.setattr(shared, "pool", legacy)
    hub = Mock()
    hub.judge.return_value = {}
    hub.write.side_effect = lambda scope, prompt, inputs, **kw: {
        "actions": create([], inputs["new_decisions"][0]["id"])
    }
    step = _runtime(shared, db, hub).steps[-1]
    Worker(db, step, 1, lease).run_job(job)
    assert len(calls) >= 4
    hub.write.assert_called_once()
    assert shared.load_episode(job.episode_id)["stage"] == 5


def test_pool_pressure_at_last_attempt_is_a_resource_wait_not_a_failure(worker, job, events):
    driver = pytest.importorskip("psycopg2.pool")
    job.stage = AddStage.ORGANIZE_ENTRIES
    job.attempt = 10
    worker.step.run.side_effect = driver.PoolError("connection pool exhausted")
    worker.run_job(job)
    call = worker.db.retry_job.call_args
    assert call.args[2] is None and not call.kwargs["count_attempt"]
    assert call.kwargs["entry_run"]["reason"] == "POOL_BUSY"
    assert events[-1]["event"] == "pool_wait"
    assert "error_type" not in events[-1]
    worker.db.fail_job.assert_not_called()


def test_pool_pressure_never_exhausts_detached_formation_or_splits_members(
    store, pending, monkeypatch
):
    driver = pytest.importorskip("psycopg2.pool")
    runtime, plan = pending
    owner = plan["attachment"]["owner"]
    with monkeypatch.context() as m:
        m.setattr(
            formation.add_runtime,
            "prepare_entries",
            Mock(side_effect=driver.PoolError("connection pool exhausted")),
        )
        for _ in range(5):
            result = runtime._complete_formation(plan, force=True)
            assert result["reason"] == "POOL_BUSY" and not result["exhausted"]
            data = store.load_episode(owner)["organize_result"]
            assert data["formation_run"]["failures"] == 0
            assert not data["formation_run"].get("token")
            assert len(data["formation_plan"]["assignments"][0]["episodes"]) == 2
    assert runtime._complete_formation(plan)["ran"]


@pytest.mark.parametrize(
    "stage",
    [AddStage.SEGMENT, AddStage.EXTRACT, AddStage.ORGANIZE_TOPICS, AddStage.ORGANIZE_ENTRIES],
)
def test_pool_wait_keeps_model_usage_without_spending_stage_budget(worker, job, events, stage):
    from memos.project_dbs.exceptions import PoolCapacityError

    job.stage = stage
    worker.db.transaction.side_effect = PoolCapacityError("no free slot")
    worker.run_job(job)
    worker.db.fail_job.assert_not_called()
    call = worker.db.retry_job.call_args
    assert call.args[2] is None and not call.kwargs["count_attempt"]
    run = call.kwargs["entry_run"]
    assert run["reason"] == "POOL_BUSY" and run["run_ms"] == 123
    assert run["usage"] == [{"calls": 2, "total_tokens": 45}] and "error" not in run
    assert events[-1]["event"] == "pool_wait"
    worker.step.run.assert_called_once()


def test_full_pool_release_preserves_already_persisted_repair_and_lease_fence(setup):
    from memos.project_dbs.exceptions import LeaseLostError, PoolCapacityError

    store, _, _, _, space, db = setup
    enqueue(store, space, "decision", 0)
    lease = timedelta(minutes=5)
    job = db.claim_job(AddStage.ORGANIZE_ENTRIES, lease)
    step = Mock()

    def repair(pending):
        with store.transaction() as cur:
            cur.execute(
                """UPDATE add_jobs SET drafts=jsonb_set(drafts,'{0,content}','"repaired"'),
                organize_result=organize_result||'{"repair_done":true}' WHERE episode_id=%s""",
                (pending.episode_id,),
            )
        raise PoolCapacityError("pool busy after durable repair")

    step.run.side_effect = repair
    Worker(db, step, 1, lease).run_job(job)
    with store.transaction() as cur:
        cur.execute(
            """SELECT *,next_retry_time>now() AS waiting FROM add_jobs WHERE episode_id=%s""",
            (job.episode_id,),
        )
        row = cur.fetchone()
    assert row["drafts"][0]["content"] == "repaired" and row["organize_result"]["repair_done"]
    assert row["stage"] == 4 and row["attempt"] == 0 and row["error"] is None
    assert row["lease_token"] is None and row["waiting"]
    detail = row["stage_events"][-1]["detail"]
    assert detail["next_stage"] == "pool_wait" and detail["reason"] == "POOL_BUSY"
    assert db.claim_job(job.stage, lease) is None
    with pytest.raises(LeaseLostError):
        db.retry_job(
            job, timedelta(seconds=1), None, count_attempt=False, entry_run={"reason": "POOL_BUSY"}
        )


@pytest.mark.parametrize("phase", ["discovery", "candidates", "attachment"])
def test_full_pool_does_not_poison_formation_planning(store, project_db, monkeypatch, phase):
    from memos.project_dbs.exceptions import PoolCapacityError
    from memos.project_memory.formation_run import FormationPlanning
    from tests.project_memory import test_add_runtime as queue

    runtime = queue._settled_runtime(store, project_db, queue._staging_hub())
    where, method = {
        "discovery": (formation.add_runtime, "pending_formation_plans"),
        "candidates": (store, "read_candidate_snapshot"),
        "attachment": (FormationPlanning, "attach"),
    }[phase]
    with monkeypatch.context() as m:
        m.setattr(where, method, Mock(side_effect=PoolCapacityError("all slots busy")))
        for _ in range(4):
            result = runtime.form_space("test", force=True)
            assert result["reason"] == "POOL_BUSY" and not result["exhausted"]
            episodes = store.read_staged("test", limit=5)
            assert len(episodes) == 2
            states = [ep["organize_result"].get("formation_planning", {}) for ep in episodes]
            assert all(not s.get("token") and not s.get("failures") for s in states)
            if phase != "discovery":
                assert any(s.get("reason") == "POOL_BUSY" for s in states)
    assert runtime.form_space("test", force=True)["ran"]
    assert store.staged_count("test") == 0


def test_sustained_pressure_waits_to_release_job_without_replaying_work(setup):
    from memos.project_dbs.pool import wait_for_capacity

    store, _, _, _, space, db = setup
    enqueue(store, space, "decision", 0)
    lease = timedelta(seconds=6)
    job = db.claim_job(AddStage.ORGANIZE_ENTRIES, lease)
    held = [db.pool.getconn() for _ in range(db.pool.maxconn)]
    step = Mock()
    started = Event()

    def borrow(pending):
        started.set()
        with db.transaction():
            pytest.fail("expected all slots to be occupied")

    step.run.side_effect = borrow
    worker = Worker(db, step, 1, lease)

    def run():
        with wait_for_capacity(0.025):
            worker.run_job(job)

    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(run)
        try:
            assert started.wait(timeout=3)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.22)
        finally:
            for conn in held:
                db.pool.putconn(conn)
        future.result(timeout=3)
    step.run.assert_called_once()
    with store.transaction() as cur:
        cur.execute(
            "SELECT stage,attempt,error,lease_token,stage_events FROM add_jobs WHERE episode_id=%s",
            (job.episode_id,),
        )
        row = cur.fetchone()
    assert row["stage"] == 4 and row["attempt"] == 0 and row["error"] is None
    assert row["lease_token"] is None
    assert row["stage_events"][-1]["detail"]["next_stage"] == "pool_wait"


def test_stale_release_and_physical_failure_cannot_loop(worker, job, events):
    from memos.project_dbs.exceptions import LeaseLostError, PoolCapacityError, ProjectDBError

    job.stage = AddStage.ORGANIZE_ENTRIES
    worker.step.run.side_effect = PoolCapacityError("busy")
    worker.db.retry_job.side_effect = [PoolCapacityError("busy"), LeaseLostError("expired")]
    worker.run_job(job)
    assert worker.db.retry_job.call_count == 2
    assert events[-1]["event"] == "lease_lost"
    worker.db.retry_job.side_effect = ProjectDBError("connection failed")
    worker.run_job(job)
    assert worker.db.retry_job.call_count == 3
