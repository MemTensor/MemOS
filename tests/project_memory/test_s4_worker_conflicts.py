"""Exercise real SQL claims, publication receipts and status across fresh S4 workers."""

from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock

import pytest

from memos.project_dbs.item import AddStage
from memos.project_memory import add_commit, entry_conflicts
from memos.project_memory.add_queue import Worker
from tests.project_memory import test_add_runtime as queue
from tests.project_memory.helpers import task_status


store, add_store = queue.store, queue.add_store


@pytest.mark.parametrize("recover", [False, True])
def test_staged_modify_receipts_survive_worker_restarts_and_only_count_conflict_retries(
    store, project_db, monkeypatch, recover
):
    hub = queue._staging_hub()
    runtime = queue._runtime(store, project_db, hub)
    queue._add(runtime, "alice", "Use 8 connections.", run=False)
    runtime.acceptance.close_open("test")
    queue.drain(project_db, runtime.steps[:3])
    lease = timedelta(minutes=5)
    original = add_commit._write_topics
    log = Mock()
    monkeypatch.setattr(entry_conflicts, "logger", log)
    attempts = []

    def conflict(cur, changes, *args):
        (item,) = changes["draft_entries"].values()
        (key,) = item["entries"]
        item["modifications"] = {key: "edit"}
        attempts.append(key)
        if recover and len(attempts) == 7:
            return original(cur, changes, *args)
        return (
            {},
            [],
            [
                {
                    "entry_type": "decision",
                    "write_type": "modify",
                    "entry_ids": [key],
                    "reason": "version_conflict",
                    "roots": [key],
                    "deferred": len(attempts) == 2,
                    "expected_version": 1,
                    "actual_version": 2,
                }
            ],
        )

    monkeypatch.setattr(add_commit, "_write_topics", conflict)
    with store.transaction() as cur:
        cur.execute("SELECT organize_result, stage_events FROM add_jobs")
        row = cur.fetchone()
        started = row["organize_result"]["topic_plan"]["s4_started_at"]
        transition = row["stage_events"][-1]
        assert transition["detail"]["next_stage"] == "organize_entries"
        assert abs(started - datetime.fromisoformat(transition["at"]).timestamp()) < 5
    arrivals = set()
    for i, elapsed in enumerate([0, 1, 10, 20, 30, 7199, 7200]):
        runtime = queue._runtime(store, project_db, hub)
        step = next(step for step in runtime.steps if step.stage == AddStage.ORGANIZE_ENTRIES)
        step.ctx = replace(
            step.ctx, clock=lambda s=elapsed: datetime.fromtimestamp(started + s, timezone.utc)
        )
        job = project_db.claim_job(step.stage, lease)
        assert job and not job.attempt
        Worker(project_db, step, 1, lease).run_job(job)
        ep = store.load_episode(job.episode_id)
        if i < 6:
            assert ep["stage"] == 4 and not ep.get("error")
            arrivals.add(ep["organize_result"]["s4_hot"]["entered"])
            assert len(arrivals) == 1
            assert ep["organize_result"]["retry"]["delay_ms"] == 0
            ledger = ep["topic_plan"]["s4_conflicts"]
            (draft,) = ledger.values()
            assert draft["ops"]["edit"]["first_conflict_at"] == started
            assert draft["ops"]["edit"]["retries"] == max(0, i - 1)
            assert ep["organize_result"]["retry"]["reason"] == (
                "HOT_QUEUE_WAIT" if i == 1 else "VERSION_CONFLICT"
            )
    assert log.warning.call_count == 1
    assert log.warning.call_args.args[1]["task_retries"] == 4
    assert log.warning.call_args.args[1]["quota"] == 3
    assert len(attempts) == 7 and len(set(attempts)) == 1
    assert ep["stage"] == (5 if recover else 6)
    if recover:
        assert not ep.get("error")
        assert "s4_hot" not in ep["organize_result"]
    else:
        assert ep["error"]["reason"] == "VERSION_CONFLICT_RETRY_EXHAUSTED"
        assert ep["error"]["attempt"] == 6
        assert task_status(store, project_db, job.task_ids[0])["status"] == "failed"
        assert "s4_hot" not in ep["organize_result"]


def test_early_formation_conflict_and_success_refresh_queue_before_receipt(
    store, project_db, monkeypatch
):
    from memos.project_memory import add_runtime, entry_publish

    runtime = queue._settled_runtime(store, project_db, queue._staging_hub())
    with monkeypatch.context() as m:
        m.setattr(runtime, "_complete_formation", lambda plan, **kw: {"ran": False})
        runtime.flush("test")
    (plan,) = add_runtime.pending_formation_plans(store, "test")
    owner = plan["attachment"]["owner"]
    original = entry_publish._write_topics

    def conflict(cur, changes, *args):
        if not changes["draft_entries"]:
            return original(cur, changes, *args)
        failures = []
        for did, item in changes["draft_entries"].items():
            (key,) = item["entries"]
            item["modifications"] = {key: did}
            failures.append(
                {
                    "draft_ids": [did],
                    "entry_type": "decision",
                    "write_type": "modify",
                    "reason": "version_conflict",
                    "roots": [key],
                    "entry_ids": [key],
                }
            )
        return {}, [], failures

    with monkeypatch.context() as m:
        m.setattr(add_runtime, "commit_formation", Mock(side_effect=ConnectionError))
        with monkeypatch.context() as first:
            first.setattr(entry_publish, "_write_topics", conflict)
            result = runtime._complete_formation(plan)
            assert result["reason"] == "STORE_UNAVAILABLE"
        data = store.load_episode(owner)["organize_result"]
        assert len(data["s4_hot"]["keys"]) == 2
        assert not data["s4_hot"]["queue_only"]
        assert data["formation_run"]["failures"] == 1
        assert all(
            op["retries"] == 0
            for d in data["formation_plan"]["s4_conflicts"].values()
            for op in d["ops"].values()
        )
        # A second lost final receipt cannot keep already published targets hot.
        result = runtime._complete_formation(plan)
        assert result["reason"] == "STORE_UNAVAILABLE"
        data = store.load_episode(owner)["organize_result"]
        assert not data["s4_hot"]["keys"] and not data["s4_hot"]["groups"]
    assert runtime._complete_formation(plan)["ran"]


def test_retargeting_drops_old_queue_and_preserves_unrelated_order_and_ownership():
    from memos.project_memory.entry_publish import _hot_progress

    def draft(key):
        return {"kind": "decision", "entries": [key], "modifications": {key: key}}

    def failure(key, target):
        return {
            "entry_type": "decision",
            "write_type": "modify",
            "reason": "version_conflict",
            "entry_ids": [key],
            "roots": [target],
            "draft_ids": [key],
        }

    both = {"draft_entries": {"a": draft("a"), "b": draft("b")}}
    hot = _hot_progress({}, both, [failure("a", "X"), failure("b", "Y")], 10)
    hot.update(holder="token", held=["decision:X", "decision:Y"])
    single = {"draft_entries": {"a": draft("a")}}
    next_ = _hot_progress(hot, single, [failure("a", "Z")], 60)
    assert next_["keys"] == ["decision:Y", "decision:Z"]
    assert next_["held"] == ["decision:Y"] and next_["holder"] == "token"
    assert next_["entered"] == 10 and not next_["queue_only"]
    last = _hot_progress(next_, {"draft_entries": {"b": draft("b")}}, [], 70)
    assert last["entered"] == 60 and last["keys"] == ["decision:Z"]
    assert not last.get("held") and not last.get("holder")
    assert not _hot_progress(last, single, [], 90)["keys"]


def test_deadlock_retries_stage_transaction_without_repeating_preparation(
    store, project_db, monkeypatch
):
    runtime = queue._runtime(store, project_db, queue._staging_hub())
    queue._add(runtime, "alice", "Use 8 connections.", run=False)
    runtime.acceptance.close_open("test")
    queue.drain(project_db, runtime.steps[:3])
    step = next(step for step in runtime.steps if step.stage == AddStage.ORGANIZE_ENTRIES)
    prepare = Mock(wraps=step.run)
    monkeypatch.setattr(step, "run", prepare)
    write = add_commit._write_topics
    attempts = []

    def before_commit(cur, changes, *args):
        attempts.append(changes["episode_id"])
        result = write(cur, changes, *args)
        if len(attempts) == 1:
            changes.clear()
            cur.execute("DO $$BEGIN RAISE SQLSTATE '40P01'; END$$")
        return result

    monkeypatch.setattr(add_commit, "_write_topics", before_commit)
    lease = timedelta(minutes=5)
    job = project_db.claim_job(step.stage, lease)
    Worker(project_db, step, 1, lease).run_job(job)
    assert store.load_episode(job.episode_id)["stage"] == 5
    assert attempts == [job.episode_id] * 2
    prepare.assert_called_once()
