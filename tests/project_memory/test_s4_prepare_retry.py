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
