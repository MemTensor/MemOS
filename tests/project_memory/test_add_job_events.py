"""Job transitions and their metrics must commit together, including failed saves."""

from datetime import datetime, timedelta
from unittest.mock import Mock

import pytest

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddStage
from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_metrics import episode_timeline
from memos.project_memory.add_queue import Worker
from memos.project_memory.add_queue.steps import extract
from memos.project_memory.judge import ModelError
from tests.project_memory import test_add_extract
from tests.project_memory.helpers import drain, model_hub


add_store = test_add_extract.add_store
space = test_add_extract.space
LEASE = timedelta(minutes=1)


def _start(store, db, attempt=0):
    test_add_extract._accept(store, db, {"role": "user", "content": "check the build"})
    hub = model_hub()
    hub.write.side_effect = lambda *_: {"episode_summary": "", "drafts": []}
    segment, step = test_add_extract._steps(db, store, hub)
    assert drain(db, [segment]) == 1
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET attempt=%s", (attempt,))
    return Worker(db, step, 1, LEASE), db.claim_job(AddStage.EXTRACT, LEASE)


def _events(store):
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT stage_events FROM add_jobs")
        return cur.fetchone()["stage_events"]


def test_pending_attachment_on_last_attempt_can_finish_successfully(
    add_store, project_db, space, monkeypatch
):
    worker, job = _start(add_store, project_db, 2)
    monkeypatch.setattr(extract, "ensure_attachments", Mock(side_effect=[1, 0]))
    worker.run_job(job)
    (current,) = project_db.get_task_jobs("task")
    assert (current.stage, current.attempt, current.error) == (AddStage.EXTRACT, 2, None)
    status = AddAcceptance(add_store, db=project_db).status("task", "member")
    metrics = status["memory_views"]["project"]["metrics"]
    assert status["status"] == "running"
    assert metrics["completed_at"] is None
    (episode,) = metrics["episodes"]
    assert episode["outcome"] == "pending" and episode["retries"] == 0
    event = _events(add_store)[-1]
    assert event["event"] == "stage_done"
    assert event["detail"]["next_stage"] == "deferred"
    assert event["detail"]["reason"] == "ATTACHMENTS_PENDING"
    assert datetime.fromisoformat(event["detail"]["retry_at"]) == current.next_retry_time
    assert drain(project_db, [worker.step]) == 1
    finished = [e for e in _events(add_store) if e["event"] == "finished"]
    assert [e["detail"]["outcome"] for e in finished] == ["skipped"]


@pytest.mark.parametrize("where", ["work", "write"])
def test_counted_failures_record_only_the_committed_transition(
    add_store, project_db, space, monkeypatch, where
):
    worker, job = _start(add_store, project_db, 1)
    error = ModelError if where == "work" else ValueError
    monkeypatch.setattr(worker.step, where, Mock(side_effect=error("private diagnostic")))
    worker.run_job(job)
    events = _events(add_store)
    assert events[-1]["event"] == "stage_done"
    assert events[-1]["detail"]["next_stage"] == "retry_wait"
    assert events[-1]["detail"]["token"] == job.lease_token
    assert "private diagnostic" not in str(events)
    if where == "work":
        with add_store.transaction() as cur:
            cur.execute(
                "UPDATE add_jobs SET organize_result=jsonb_set(organize_result, '{retry_clock,until}', '0')"
            )
        assert drain(project_db, [worker.step]) == 0
        events = _events(add_store)
        assert sum(e["event"] == "finished" for e in events) == 1
        assert events[-1]["detail"]["reason"] == "ADD_STAGE_TIMEOUT"
        return
    assert drain(project_db, [worker.step]) == 1
    events = _events(add_store)
    assert sum(e["event"] == "finished" for e in events) == 1
    assert events[-1]["detail"]["outcome"] == "failed"
    assert [e["detail"]["next_stage"] for e in events if e["event"] == "stage_done"] == [
        "extract",
        "retry_wait",
        "failed",
    ]
    assert events[-2]["detail"]["error"] == error.__name__
    assert "run_ms" in events[-2]["detail"]


def test_rolled_back_retry_and_stale_lease_publish_no_result(
    add_store, project_db, space, monkeypatch
):
    worker, job = _start(add_store, project_db, 2)
    before = _events(add_store)
    monkeypatch.setattr(worker.step, "work", Mock(side_effect=ModelError("timeout")))
    with monkeypatch.context() as patch:
        patch.setattr(sql, "job_event", Mock(side_effect=ValueError("rollback")))
        worker.run_job(job)
    assert _events(add_store) == before
    (current,) = project_db.get_task_jobs("task")
    assert current.lease_token == job.lease_token
    with add_store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET lease_until=now()-interval '1 second'")
    newer = project_db.claim_job(AddStage.EXTRACT, LEASE)
    reclaimed = _events(add_store)
    worker.run_job(job)
    assert _events(add_store) == reclaimed
    with pytest.raises(LeaseLostError):
        project_db.fail_job(job, {"type": "timeout"})
    assert _events(add_store)[-1]["detail"]["token"] == newer.lease_token


def test_legacy_false_finish_cannot_end_a_running_job():
    result = episode_timeline(
        {"id": "old", "outcome": "pending"},
        [{"event": "finished", "at": datetime.now().astimezone(), "detail": {"outcome": "failed"}}],
    )
    assert result["finished_at"] is None and result["outcome"] == "pending"
