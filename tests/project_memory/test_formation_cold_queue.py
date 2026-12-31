"""A cold arrival reaches Formation even during a backlog or a very long timer tick."""

from threading import Event, current_thread
from unittest.mock import Mock

from memos.project_memory.judge import Answer
from tests.project_memory import test_add_runtime as queue


store = queue.store
add_store = queue.add_store


def test_s4_cold_commit_wakes_real_formation_and_publishes_topic(store, project_db, monkeypatch):
    hub = queue._staging_hub()
    hub.has_topic_jev = True

    def judge(scope, state, questions):
        if scope == "episode.formation.create":
            return {k: Answer(k, "create", confidence=0.56) for k in questions}
        return {}

    hub.judge.side_effect = judge
    runtime = queue._runtime(store, project_db, hub, worker=True, scan_seconds=3600)
    with store.transaction() as cur:
        cur.execute("UPDATE spaces SET last_formation_time=now() WHERE id='test'")
    scanned, done = Event(), Event()
    form = runtime.form_space
    results = []

    def discover():
        scanned.set()
        return []

    def run(space_id, *, force=False):
        results.append((form(space_id, force=force), current_thread(), force))
        done.set()
        return results[-1][0]

    monkeypatch.setattr(store, "staged_space_ids", Mock(side_effect=discover))
    monkeypatch.setattr(runtime, "form_space", run)
    runtime.start()
    try:
        assert scanned.wait(3)
        queue._add(runtime, "starter", "Use a pool of eight connections.", run=False)
        (episode,) = runtime.acceptance.close_open("test")
        assert done.wait(15)
        ((result, thread, force),) = results
        assert thread is runtime._formation_thread and not force
        assert result["ran"] and result["created_topic_ids"] == [result["moved"][episode]]
        assert store.staged_count("test") == 0
        store.staged_space_ids.assert_called_once()
    finally:
        runtime.stop()


def test_cold_arrivals_behind_deferred_work_get_a_first_attempt(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime

    monkeypatch.setattr(add_runtime, "FORMATION_BATCH_SIZE", 2)
    hub = queue._staging_hub(formation_error=True)
    runtime = queue._runtime(store, project_db, hub)
    for user in ("blocked", "deferred"):
        queue._add(runtime, user, "Use a pool of eight connections.", run=False)
    previous = runtime.acceptance.close_open("test")
    queue._drain(runtime)
    assert runtime.form_space("test")["deferred"]
    queue._add(runtime, "starter", "Use a ten second timeout.", run=False)
    (fresh,) = runtime.acceptance.close_open("test")
    queue._drain(runtime)
    hub.write.side_effect = queue._staging_hub(cluster=False).write.side_effect
    assert runtime.form_space("test")["ran"]
    assert store.load_episode(fresh)["staged_attempts"] == 1
    assert all(store.load_episode(eid)["staged_attempts"] == 1 for eid in previous)


def test_coalesced_notifications_cover_multiple_cold_pages(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime

    monkeypatch.setattr(add_runtime, "FORMATION_BATCH_SIZE", 2)
    runtime = queue._runtime(
        store, project_db, queue._staging_hub(cluster=False), worker=True, scan_seconds=3600
    )
    monkeypatch.setattr(runtime.queue, "start", Mock())
    scanning, release, done = Event(), Event(), Event()
    checks = []
    form = runtime.form_space

    def discover():
        scanning.set()
        release.wait(10)
        return []

    def run(space_id):
        result = form(space_id)
        checks.append(result)
        if len(checks) == 2:
            done.set()
        return result

    monkeypatch.setattr(store, "staged_space_ids", discover)
    monkeypatch.setattr(runtime, "form_space", run)
    runtime.start()
    try:
        assert scanning.wait(3)
        for i in range(3):
            queue._add(runtime, str(i), "Use a ten second timeout.", run=False)
        runtime.acceptance.close_open("test")
        queue._drain(runtime)
        release.set()
        assert done.wait(4)
        assert [r["staged"] for r in checks] == [2, 1]
        assert [ep["staged_attempts"] for ep in store.read_staged("test")] == [1, 1, 1]
    finally:
        release.set()
        runtime.stop()


def test_frequent_fast_attempts_do_not_starve_earlier_retries(store, project_db):
    from datetime import timedelta

    runtime = queue._runtime(store, project_db, queue._staging_hub(cluster=False))
    queue._add(runtime, "starter", "Use a pool of eight connections.", run=False)
    (first,) = runtime.acceptance.close_open("test")
    queue._drain(runtime)
    assert runtime.form_space("test")["ran"]
    last = store.read_space("test")["last_formation_at"]
    queue._add(runtime, "next", "Use a pool of nine connections.", run=False)
    runtime.acceptance.close_open("test")
    queue._drain(runtime)
    assert runtime.form_space("test")["ran"]
    assert store.load_episode(first)["staged_attempts"] == 1
    runtime.now = lambda: last + timedelta(minutes=30)
    assert runtime.form_space("test")["ran"]
    assert store.load_episode(first)["staged_attempts"] == 2


def test_resuming_an_interrupted_plan_rechecks_waiting_cold_arrivals(
    store, project_db, monkeypatch
):
    from memos.project_memory import entry_publish

    runtime = queue._settled_runtime(store, project_db, queue._staging_hub())
    with monkeypatch.context() as patch:
        patch.setattr(entry_publish, "_finish", Mock(side_effect=ConnectionError))
        assert runtime.flush("test")["formation"]["reason"] == "STORE_UNAVAILABLE"

    queue._add(runtime, "starter", "Keep a ten second pool timeout.", run=False)
    (fresh,) = runtime.acceptance.close_open("test")
    queue._drain(runtime)
    monkeypatch.setattr(runtime, "_notify_formation", Mock())
    assert runtime.form_space("test")["ran"]
    assert store.load_episode(fresh)["awaiting_formation"]
    runtime._notify_formation.assert_called_once_with("test")
    assert fresh in runtime.form_space("test")["moved"]
