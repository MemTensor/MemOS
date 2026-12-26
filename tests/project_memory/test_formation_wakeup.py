"""Only committed cold-start Episodes wake the background Formation worker."""

from dataclasses import replace
from threading import Event, current_thread
from unittest.mock import Mock

import pytest

from memos.project_dbs.exceptions import LeaseLostError
from memos.project_memory.add_queue.steps import entries
from tests.project_memory import test_add_runtime as q


store = q.store
add_store = q.add_store


@pytest.fixture
def runtime(store, project_db, monkeypatch):
    prepare = entries.prepare_entries

    def prepare_staged(ctx, plan, *, job, **kwargs):
        changes = prepare(ctx, plan, job=job, **kwargs)
        if changes.get("staging"):
            changes["staging"]["cold_start"] = job.user_id != "warm"
        return changes

    monkeypatch.setattr(entries, "prepare_entries", prepare_staged)
    instance = q._runtime(store, project_db, q._staging_hub(), worker=True, scan_seconds=3600)
    # Claim jobs synchronously with real Workers to control the S4/scan ordering.
    monkeypatch.setattr(instance.queue, "start", Mock())
    yield instance
    instance.stop()


def _stage(runtime, user):
    q._add(runtime, user, "Pool size is 8 connections.", run=False)
    runtime.acceptance.close_open("test")
    q._drain(runtime)


def test_only_committed_cold_staging_wakes_formation(runtime, store, monkeypatch):
    scanned, checked = Event(), Event()

    def discover():
        scanned.set()
        return []

    scan = Mock(side_effect=discover)
    monkeypatch.setattr(store, "staged_space_ids", scan)
    calls = []

    def check(space_id, *, force=False):
        calls.append((space_id, force, store.staged_count(space_id), current_thread()))
        checked.set()
        return {"ran": False}

    monkeypatch.setattr(runtime, "form_space", check)
    _stage(runtime, "manual")
    runtime.start()
    assert scanned.wait(3)
    step = runtime.steps[-1]
    notify = Mock(wraps=step.ctx.on_cold_staged)
    monkeypatch.setattr(step, "ctx", replace(step.ctx, on_cold_staged=notify))
    _stage(runtime, "warm")
    save = step.save

    def rollback(tx, job, result):
        save(tx, job, result)
        raise LeaseLostError("rollback after writing the receipt")

    with monkeypatch.context() as patch:
        patch.setattr(step, "save", rollback)
        _stage(runtime, "rolled-back")
    assert store.staged_count("test") == 2
    notify.assert_not_called()
    _stage(runtime, "cold")
    notify.assert_called_once_with("test")
    assert checked.wait(3), "S4 did not wake Formation before the next timer scan"
    assert calls == [("test", False, 3, runtime._formation_thread)]
    scan.assert_called_once()


def test_wakeups_coalesce_and_survive_in_flight_checks(runtime, store, monkeypatch):
    scanning, release_scan, checking, release_check, finished = (Event() for _ in range(5))
    calls = []

    scan = Mock(side_effect=[["busy", "later", "test"], []])

    def check(space_id, *, force=False):
        calls.append((space_id, force, current_thread()))
        if space_id == "busy":
            scanning.set()
            release_scan.wait(5)
        elif space_id == "test":
            checking.set()
            release_check.wait(5)
        elif space_id == "last":
            finished.set()
        return {"ran": False}

    monkeypatch.setattr(store, "staged_space_ids", scan)
    monkeypatch.setattr(runtime, "form_space", check)
    runtime.start()
    try:
        assert scanning.wait(3)
        for _ in range(10):
            runtime._notify_formation("test")
        release_scan.set()
        assert checking.wait(3)
        for _ in range(10):
            runtime._notify_formation("test")
        runtime._notify_formation("other")
        runtime._notify_formation()  # A timer tick overlaps a wakeup for the next Space.
        runtime._notify_formation("later")
        runtime._notify_formation("last")
        release_check.set()
        assert finished.wait(3)
        worker = runtime._formation_thread
        expected = ("busy", "test", "test", "other", "later", "last")
        assert calls == [(s, False, worker) for s in expected]
        scan.assert_called_once()
    finally:
        release_scan.set()
        release_check.set()
        runtime.stop()
    assert not worker.is_alive()
    runtime._notify_formation("stopped")
    finished.clear()
    runtime.start()
    runtime._notify_formation("last")
    assert finished.wait(3)
    assert calls[len(expected) :] == [("last", False, runtime._formation_thread)]


def test_cold_arrival_rechecks_after_another_worker_releases_space(runtime, store, monkeypatch):
    from memos.project_memory.formation_run import formation_session

    scanned, busy, completed = Event(), Event(), Event()
    form = runtime.form_space

    def discover():
        scanned.set()
        return []

    def check(space_id):
        result = form(space_id)
        if result.get("reason") == "FORMATION_RUNNING":
            busy.set()
        if result["ran"]:
            completed.set()
        return result

    monkeypatch.setattr(store, "staged_space_ids", Mock(side_effect=discover))
    monkeypatch.setattr(runtime, "form_space", check)
    runtime.start()
    assert scanned.wait(3)
    with formation_session(runtime.db.config, "test") as acquired:
        assert acquired
        _stage(runtime, "cold")
        assert busy.wait(3)
        (ep,) = store.read_staged("test")
        assert ep["awaiting_formation"] and ep["staged_attempts"] == 0
    assert completed.wait(5), "A busy Space dropped the wakeup until the next periodic scan"
    assert store.staged_count("test") == 0
    store.staged_space_ids.assert_called_once()
