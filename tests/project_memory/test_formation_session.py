"""A detached Formation cannot keep using pooled writers after its session lock is lost."""

from contextvars import copy_context
from unittest.mock import Mock

import pytest

from memos.project_memory import add_runtime, formation_run
from memos.project_memory.add_merge import StaleSnapshot
from tests.project_memory import test_add_runtime as queue


store, add_store = queue.store, queue.add_store


def _lock_connection():
    _, conn, _, _ = formation_run._session.get()
    return conn


def test_lost_lock_cannot_be_replaced_by_peer_ownership(store, project_db):
    with formation_run.formation_session(project_db.config, "test") as acquired:
        assert acquired
        original = copy_context()
        lock = _lock_connection()
        with store.transaction() as cur:
            formation_run.check_formation_session("test", cur=cur)
        with lock.cursor() as cur:
            cur.execute("SELECT pg_advisory_unlock_all()")
        with formation_run.formation_session(project_db.config, "test") as peer:
            assert peer
            formation_run.check_formation_session("test")
            with store.transaction() as cur, pytest.raises(StaleSnapshot):
                original.run(formation_run.check_formation_session, "test", cur=cur)
        with pytest.raises(StaleSnapshot):
            formation_run.check_formation_session("test")
    assert lock.closed and formation_run._session.get() is None


def test_session_loss_before_page_stops_planning(store, project_db, monkeypatch):
    runtime = queue._settled_runtime(store, project_db, queue._staging_hub())
    staged = store.read_staged("test")

    def pages(*args, **kwargs):
        _lock_connection().close()
        yield staged

    monkeypatch.setattr(runtime, "_formation_batches", pages)
    plan = Mock(side_effect=AssertionError("planned a page after losing its lock"))
    monkeypatch.setattr(runtime, "_form_batch", plan)
    assert runtime.form_space("test", force=True)["reason"] == "FORMATION_CONFLICT"
    plan.assert_not_called()


@pytest.mark.parametrize("attached", [False, True])
def test_session_loss_stops_final_receipts(store, project_db, monkeypatch, attached):
    runtime = queue._settled_runtime(store, project_db, queue._staging_hub(cluster=attached))
    prepare = add_runtime.prepare_entries

    def disconnect(*args, **kwargs):
        lock = _lock_connection()
        changes = prepare(*args, **kwargs)
        lock.close()
        return changes

    monkeypatch.setattr(add_runtime, "prepare_entries", disconnect)
    commit = Mock(wraps=add_runtime.commit_formation)
    monkeypatch.setattr(add_runtime, "commit_formation", commit)
    assert runtime.form_space("test", force=True)["reason"] == "FORMATION_CONFLICT"
    commit.assert_not_called()
    assert store.staged_count("test") == 2


def test_loss_before_resuming_claim_prevents_s4(store, project_db, monkeypatch):
    runtime = queue._settled_runtime(store, project_db, queue._staging_hub())
    run = Mock(side_effect=AssertionError("started S4 after losing its lock"))
    monkeypatch.setattr(runtime, "_run_formation", run)

    def pending(*args):
        _lock_connection().close()
        return [{"space_id": "test"}]

    monkeypatch.setattr(add_runtime, "pending_formation_plans", pending)
    assert runtime.form_space("test")["reason"] == "FORMATION_CONFLICT"
    run.assert_not_called()


def test_lost_lock_rolls_back_early_s4_publication(store, project_db, monkeypatch):
    from memos.project_memory import entry_publish

    runtime = queue._settled_runtime(store, project_db, queue._staging_hub())
    write = entry_publish._write_topics
    interrupted = []

    def disconnect(*args, **kwargs):
        result = write(*args, **kwargs)
        if not interrupted:
            with _lock_connection().cursor() as cur:
                cur.execute("SELECT pg_advisory_unlock_all()")
            interrupted.append(True)
        return result

    monkeypatch.setattr(entry_publish, "_write_topics", disconnect)
    assert runtime.form_space("test", force=True)["reason"] == "FORMATION_CONFLICT"
    assert interrupted
    (pending,) = add_runtime.pending_formation_plans(store, "test")
    assert not pending["assignments"][0].get("overview_fields")
    assert not pending.get("s4_committed")
    assert project_db.list_topics("test", published_only=True).total == 0


@pytest.mark.parametrize("phase", ["claim", "attach", "defer", "commit"])
def test_lost_session_prevents_planning_writes(store, project_db, monkeypatch, phase):
    hub = queue._staging_hub(cluster=phase != "commit", formation_error=phase == "defer")
    runtime = queue._settled_runtime(store, project_db, hub)
    staged = store.read_staged("test")
    target = add_runtime if phase == "commit" else formation_run.FormationPlanning
    method = "commit_formation" if phase == "commit" else phase
    original = getattr(target, method)

    def disconnected(*args, **kwargs):
        _lock_connection().close()
        return original(*args, **kwargs)

    monkeypatch.setattr(target, method, disconnected)
    assert runtime.form_space("test")["reason"] == "FORMATION_CONFLICT"
    assert store.read_topics("test") == []
    assert store.read_space("test")["last_formation_at"] is None
    assert all(ep["staged_attempts"] == 0 for ep in store.read_staged("test"))
    assert all(
        not store.load_episode(ep["id"])["organize_result"].get("formation_plan") for ep in staged
    )
    # Losing the Space lock is not a failed model call. A new owner must
    # get its complete internal retry budget.
    assert all(
        "formation_planning" not in store.load_episode(ep["id"])["organize_result"] for ep in staged
    )
    if phase == "claim":
        assert not any(call.args[0] == "episode.formation" for call in hub.write.call_args_list)
