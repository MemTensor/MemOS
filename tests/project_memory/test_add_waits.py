"""Add wall-clock accounting for direct PostgreSQL claims and old event logs."""

from datetime import timedelta

import pytest

from memos.project_dbs.item import AddStage
from memos.project_memory.add_metrics import episode_timeline
from tests.project_memory import test_add_store
from tests.project_memory.test_add_metrics import T0, _event


add_store = test_add_store.add_store


def _claim(at, token, **extra):
    return _event("claimed", at, token=token, timing=extra)


def _done(at, token, run, target="done", **extra):
    return _event(
        "stage_done", at, token=token, run_ms=run, next_stage=target, applied=True, **extra
    )


def _at(seconds):
    return (T0 + timedelta(seconds=seconds)).isoformat()


def _timeline(*events, end):
    return episode_timeline(
        {"id": "e", "closed_at": T0, "outcome": "skipped"},
        [*events, _event("finished", end, outcome="skipped")],
    )


def test_direct_claim_separates_backoff_from_late_pickup_without_publication():
    result = _timeline(
        _claim(0.35, "a"),
        _done(0.38, "a", 20, "retry_wait", retry_at=_at(5.38)),
        _claim(5.53, "b"),
        _done(5.57, "b", 30),
        end=5.58,
    )
    assert (result["publishes"], result["claims"], result["retries"]) == (0, 2, 1)
    assert [s["queue_ms"] for s in result["stages"]] == [350, 150]
    assert result["stages"][1]["ready_at"] == _at(5.38)
    assert result["retry_wait_ms"] == 5000
    assert result["queue_ms"] == 500
    assert result["run_ms"] == 50
    assert result["other_ms"] == 30
    assert result["unknown_ms"] == 0


@pytest.mark.parametrize(
    "reason,bucket", [("ATTACHMENTS_PENDING", "attachment_wait_ms"), (None, "deferred_ms")]
)
def test_deferral_has_priority_over_a_concurrent_dependency(reason, bucket):
    result = _timeline(
        _claim(1, "a", predecessor_at=_at(0.8)),
        _done(1.1, "a", 100, "deferred", retry_at=_at(3.1), reason=reason),
        _claim(4, "b", predecessor_at=_at(3.8)),
        _done(4.1, "b", 100),
        end=4.1,
    )
    assert result["retries"] == result["retry_wait_ms"] == 0
    assert result[bucket] == 2000
    assert result["predecessor_wait_ms"] == 1500
    assert result["queue_ms"] == 400
    assert result["run_ms"] == 200
    assert result["other_ms"] == 0


def test_missing_old_deadline_and_predecessor_are_unknown_not_zero_wait():
    result = _timeline(
        _event("claimed", 1, token="a"),
        _done(1.2, "a", 200, "retry_wait"),
        _claim(6.4, "b", has_predecessor=True),
        _done(6.6, "b", 200),
        end=6.6,
    )
    assert result["unknown_ms"] == 6200
    assert result["stages"][1]["queue_ms"] is None
    assert result["other_ms"] == 0


def test_lost_worker_time_does_not_count_as_queue_or_twice_as_run():
    result = _timeline(
        _claim(1, "a"),
        _claim(4, "b", lease_expired_at=_at(3)),
        _done(4.5, "b", 500),
        end=4.5,
    )
    assert result["unfinished_stages"] == 1
    assert result["queue_ms"] == 2000
    assert result["unknown_ms"] == 2000
    assert result["run_ms"] == 500


def test_still_waiting_does_not_charge_the_future_deadline():
    result = episode_timeline(
        {
            "id": "e",
            "closed_at": T0,
            "outcome": "pending",
            "observed_at": T0 + timedelta(seconds=2),
        },
        [_claim(0.5, "a"), _done(0.6, "a", 100, "retry_wait", retry_at=_at(5.6))],
    )
    assert result["finished_at"] is result["processing_ms"] is None
    assert result["retry_wait_ms"] == 1400


def test_s1_wait_ends_when_predecessor_passes_s1_not_at_last_update(add_store, project_db):
    from types import SimpleNamespace

    from memos.project_memory.add_acceptance import AddAcceptance
    from memos.project_memory.add_queue import Worker
    from memos.project_memory.add_queue.steps import SegmentStep, StepContext
    from tests.project_memory.helpers import model_hub

    with add_store.transaction() as cur:
        cur.execute("INSERT INTO spaces(id,project_id,space_name) VALUES ('s','p','S')")
    client = AddAcceptance(add_store, db=project_db)
    for task in ("a", "b"):
        client.accept(
            SimpleNamespace(
                task_id=task,
                user_id="member",
                space_ids=["s"],
                session_id="chat",
                messages=[{"role": "user", "message_id": task, "content": "build"}],
            )
        )
        client.close_open("s")
    lease = timedelta(minutes=1)
    first = project_db.claim_job(AddStage.SEGMENT, lease)
    assert project_db.claim_job(AddStage.SEGMENT, lease) is None
    with add_store.transaction() as cur:
        cur.execute("SELECT pg_sleep(0.05)")
    Worker(
        project_db, SegmentStep(project_db, StepContext(add_store, model_hub())), 1, lease
    ).run_job(first)
    (prior,) = project_db.get_task_jobs("a")
    release = prior.stage_events[-1].at
    assert project_db.claim_job(AddStage.EXTRACT, lease)
    second = project_db.claim_job(AddStage.SEGMENT, lease)
    assert second.stage_events[-1].detail["timing"]["predecessor_at"] == release
    metrics = client.status("b", "member")["memory_views"]["project"]["metrics"]
    assert metrics["episodes"][0]["predecessor_wait_ms"] >= 45
