"""S4 preparation and storage retries retain their own diagnosis and wait time."""

from datetime import timedelta
from unittest.mock import Mock

import pytest

from memos.project_dbs.exceptions import ProjectDBError
from memos.project_dbs.item import AddStage
from memos.project_memory.config import s4_settings
from memos.project_memory.judge import ModelError
from tests.project_memory import test_add_logging as log
from tests.project_memory import test_s4_formation_conflicts as formation


job, worker, events = log.job, log.worker, log.events
store, add_store, pending = formation.store, formation.add_store, formation.pending


@pytest.mark.parametrize("phase", ["prepare", "commit"])
@pytest.mark.parametrize(
    "failure,reason",
    [
        (ConnectionError, "STORE_UNAVAILABLE"),
        (ProjectDBError, "STORE_UNAVAILABLE"),
        (ModelError, "MODEL_CALL_FAILED"),
        (ValueError, "PREPARE_FAILED"),
    ],
)
def test_retry_log_and_receipt_identify_failed_phase_without_content(
    worker, job, events, phase, failure, reason, caplog
):
    job.stage = AddStage.ORGANIZE_ENTRIES
    operation = worker.step.run if phase == "prepare" else worker.step.save
    operation.side_effect = failure("confidential-data")
    worker.run_job(job)
    call = worker.db.retry_job.call_args
    assert call.args[2]["reason"] == reason
    assert call.kwargs["count_attempt"]
    run = call.kwargs["entry_run"]
    assert run["failure_phase"] == phase and run["error"] == failure.__name__
    assert run["retry_delay_ms"] == round(call.args[1].total_seconds() * 1000)
    assert events[-1]["reason"] == reason and events[-1]["failure_phase"] == phase
    assert events[-1]["error_type"] == failure.__name__
    assert "confidential-data" not in str([call, events, caplog.text])


@pytest.mark.parametrize("phase", ["prepare", "commit"])
@pytest.mark.parametrize("kind", ["pool", "connection", "serialization"])
def test_driver_failures_keep_their_type_and_storage_budget(worker, job, phase, kind):
    pg = pytest.importorskip("psycopg2")
    pool = pytest.importorskip("psycopg2.pool")
    exc = {
        "pool": pool.PoolError,
        "connection": pg.OperationalError,
        "serialization": pg.errors.SerializationFailure,
    }[kind]
    job.stage = AddStage.ORGANIZE_ENTRIES
    job.attempt = s4_settings().max_retries
    operation = worker.step.run if phase == "prepare" else worker.step.save
    operation.side_effect = exc("private")
    worker.run_job(job)
    call = worker.db.retry_job.call_args
    assert call.args[2]["reason"] == "STORE_UNAVAILABLE"
    assert call.args[2]["retry_exhausted"]
    assert call.kwargs["entry_run"]["retry_delay_ms"] == 0
    assert "private" not in str((call.args[2], call.kwargs))


@pytest.mark.parametrize("failure", [ConnectionError, ValueError, ModelError, TimeoutError])
def test_retries_back_off_but_do_not_wait_thousands_of_seconds(worker, job, failure):
    job.stage = AddStage.ORGANIZE_ENTRIES
    worker.step.run.side_effect = failure()
    for attempt in [0, 1, 2, 9]:
        job.attempt = attempt
        worker.run_job(job)
        delay = worker.db.retry_job.call_args.args[1]
        limit = min(5 * 2**attempt, 60)
        assert timedelta(seconds=limit * 0.8) <= delay <= timedelta(seconds=limit)


def test_database_slot_timeout_is_a_storage_failure():
    from unittest.mock import patch

    from memos.project_memory.add_store import PostgresAddStore

    store = Mock()
    store._entry_slots.acquire.return_value = False
    with (
        patch("memos.project_memory.entry_checkpoint.active", return_value=True),
        pytest.raises(ProjectDBError),
        PostgresAddStore._entry_slot(store),
    ):
        pytest.fail("unavailable slot yielded")
    store._entry_slots.release.assert_not_called()


def test_formation_classifies_database_outage_without_splitting_members(
    store, pending, monkeypatch, caplog
):
    pg = pytest.importorskip("psycopg2")
    runtime, plan = pending
    owner = plan["attachment"]["owner"]
    monkeypatch.setattr(
        formation.add_runtime,
        "prepare_entries",
        Mock(side_effect=pg.OperationalError("confidential-data")),
    )
    for i in (1, 2, 3):
        result = runtime._complete_formation(plan, force=True)
        assert result["reason"] == "STORE_UNAVAILABLE"
        data = store.load_episode(owner)["organize_result"]
        assert data["formation_run"]["failures"] == i
        assert data["formation_run"]["failure_phase"] == "prepare"
        assert data["formation_run"]["error_type"] == "OperationalError"
        assert len(data["formation_plan"]["assignments"][0]["episodes"]) == 2
    assert "confidential-data" not in caplog.text


def test_backoff_limit_is_configurable_at_worker_startup(monkeypatch):
    from memos.project_memory import entry_retry
    from memos.project_memory.config import S4Settings

    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_RETRY_MAX_SECONDS", "12")
    monkeypatch.setattr(entry_retry, "s4_settings", S4Settings.from_env)
    assert 9.6 <= entry_retry.retry_delay(1000).total_seconds() <= 12
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_RETRY_MAX_SECONDS", "-1")
    with pytest.raises(ValueError, match="RETRY_MAX_SECONDS"):
        S4Settings.from_env()


@pytest.mark.parametrize("reason", ["model_call_failed", "entry_not_in_topic"])
def test_published_retry_waits_in_the_database_then_recovers(
    store, project_db, monkeypatch, reason
):
    from memos.project_memory import add_commit
    from memos.project_memory.add_queue import Worker
    from tests.project_memory import test_add_runtime as queue

    runtime = queue._runtime(store, project_db, queue._staging_hub())
    queue._add(runtime, "alice", "Use 8 connections.", run=False)
    runtime.acceptance.close_open("test")
    queue.drain(project_db, runtime.steps[:3])
    lease = timedelta(minutes=5)
    step = runtime.steps[-1]
    worker = Worker(project_db, step, 1, lease)

    def fail(cur, changes, *args):
        (item,) = changes["draft_entries"].values()
        return {}, [], [{"entry_type": "decision", "reason": reason, "entry_ids": item["entries"]}]

    with monkeypatch.context() as m:
        m.setattr(add_commit, "_write_topics", fail)
        for n in range(2):
            job = project_db.claim_job(step.stage, lease)
            assert job
            worker.run_job(job)
            assert project_db.claim_job(step.stage, lease) is None
            with store.transaction() as cur:
                cur.execute(
                    """SELECT stage,attempt,lease_token,stage_events,organize_result,
                    extract(epoch FROM (next_retry_time-clock_timestamp())) AS delay
                    FROM add_jobs WHERE episode_id=%s""",
                    (job.episode_id,),
                )
                row = cur.fetchone()
                assert row["stage"] == 4 and not row["attempt"] and not row["lease_token"]
                assert 0 < row["delay"] <= 5 * 2**n
                retry = row["organize_result"]["retry"]
                assert 4000 * 2**n <= retry["delay_ms"] <= 5000 * 2**n
                assert row["stage_events"][-1]["detail"]["retry_delay_ms"] == retry["delay_ms"]
                assert not row["organize_result"]["s4_hot"]["keys"]
                cur.execute(
                    "UPDATE add_jobs SET next_retry_time=now()-interval '1s' WHERE episode_id=%s",
                    (job.episode_id,),
                )
    recovered = project_db.claim_job(step.stage, lease)
    assert recovered.episode_id == job.episode_id
    worker.run_job(recovered)
    assert store.load_episode(recovered.episode_id)["stage"] == 5


@pytest.mark.usefixtures("mock_add_json")
def test_model_backoff_never_delays_an_unrelated_queued_retry(monkeypatch):
    from memos.project_dbs.item import JsonPart
    from memos.project_memory.add_queue.steps import entries
    from memos.project_memory.add_queue.steps.common import AddResult
    from tests.project_memory.test_add_entry_retry import _job, _step
    from tests.project_memory.test_s4_waiters import changes, failure

    failures = [failure(), failure("b", reason="model_call_failed", draft_ids=["other"])]
    receipt = {"topic_ids": [], "entries_failed": failures}
    monkeypatch.setattr(entries, "commit_changeset", Mock(return_value=receipt))
    plan = {"staging_episode": {"drafts": [{"draft_id": "d"}, {"draft_id": "other"}]}}
    job = _job(space_id="s", organize_result=JsonPart.model_validate({"topic_plan": plan}))
    cur = Mock()
    result = AddResult(target=AddStage.DONE, data={"changeset": changes()})
    _step(entries.EntryStep).write(cur, None, job, result)
    data = cur.execute.call_args.args[1][1].adapted
    assert not result.error and data["s4_hot"]["keys"] == ["experience:a"]
    assert data["retry"]["reason"] == "MODEL_CALL_FAILED"
    assert data["retry"]["delay_ms"] == 0
