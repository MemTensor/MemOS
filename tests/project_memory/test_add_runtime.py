"""The Add runtime of one process: acceptance, the Add queue's workers, the timer, quiet-Space
Formation and flush (PostgreSQL; no Redis)."""

import os
import runpy
import threading
import time

from datetime import timedelta
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from dotenv import dotenv_values

from memos.project_memory import entry_publish
from memos.project_memory.add_queue import QueueSettings
from memos.project_memory.add_runtime import EpisodeAddRuntime, RuntimeSettings
from memos.project_memory.judge import Answer, ModelError
from memos.project_memory.store import RetrievalStore, Scope
from memos.project_memory.views import budget
from tests.project_memory.helpers import (
    add_store_on,
    drain,
    extract_reply,
    model_hub,
    project_db_on,
    status_reply,
)


@pytest.fixture
def store():
    dsn = os.getenv("PG_TEST_DSN")
    if not dsn:
        pytest.skip("PG_TEST_DSN is required")
    db = add_store_on(
        {"dsn": dsn, "schema_name": f"add_pipeline_{uuid4().hex}", "embedding_dimension": 3},
    )
    with db.transaction() as cur:
        cur.execute("INSERT INTO spaces (id, space_name, project_id) VALUES ('test','T','project')")
    yield db
    with db.transaction() as cur:
        from psycopg2 import sql

        cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(db.schema_name)))
    db.pool.closeall()


@pytest.fixture
def add_store(store):
    """The store under the name the shared project_db fixture builds on."""
    return store


def _runtime(store, project_db, hub, *, worker=False, **settings):
    return EpisodeAddRuntime(
        store,
        hub,
        project_db,
        RuntimeSettings(**settings),
        # idle_max_seconds = idle_seconds: no backoff, so the background test stays quick.
        queue_settings=QueueSettings(worker=worker, s1_threads=1, s2_threads=1, s3_threads=1,
                                     s4_threads=1, idle_seconds=1, idle_max_seconds=1),
    )  # fmt: skip


def _drain(runtime):
    return drain(runtime.db, runtime.steps)


def _confirmed(topic_id):
    return {
        "attachments": [
            {
                "topic_id": topic_id,
                "relationship": "same_work",
                "same_deliverable": True,
                "positive_basis": "same_goal",
                "independently_deliverable": False,
                "affects_existing_decisions": True,
            }
        ]
    }


def _staging_hub(*, cluster=True, formation_error=False):
    """A hub that stages every Episode and clusters all of them when asked."""
    hub = model_hub()

    pending = []

    def write(scope, _prompt, inputs):
        if scope == "episode.summary" or scope.startswith("episode.extract."):
            (message,) = inputs["episode"]
            return extract_reply(
                scope,
                {
                    "episode_summary": "connection pool sizing " + message["content"],
                    "drafts": [
                        {
                            "kind": "decision",
                            "message_id": message["id"],
                            "quote": message["content"],
                            "content": message["content"],
                        }
                    ],
                },
            )
        if scope == "episode.assign":
            if inputs["episode_summary"] in pending:
                pending.remove(inputs["episode_summary"])
                return _confirmed(inputs["candidates"][0]["id"])
            return {"attachments": []}
        if scope == "episode.formation":
            if formation_error:
                raise ModelError("Formation down")
            if not cluster:
                return {
                    "clusters": [],
                    "remain_staged": [
                        {"episode_id": ep["id"], "reason": "ambiguous"} for ep in inputs["episodes"]
                    ],
                }
            ids = [ep["id"] for ep in inputs["episodes"]]
            if inputs["existing_topics"]:
                pending.extend(ep["summary"] for ep in inputs["episodes"])
                return {
                    "clusters": [],
                    "remain_staged": [
                        {"episode_id": eid, "reason": "existing_work"} for eid in ids
                    ],
                }
            return {
                "clusters": [
                    {
                        "episode_ids": ids,
                        "name": "Connection pool sizing",
                        "deliverable": "connection pool sizing",
                        "independently_deliverable": True,
                        "affects_existing_decisions": False,
                    }
                ]
            }
        if scope == "dec.status":
            return status_reply(inputs)
        if scope == "episode.metadata":
            return {
                "summary": "Connection pool",
                "description": "当前做法：Use a shared pool.\n\n当前进展：Connection pool sizing",
            }
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write
    return hub


def _add(runtime, user, content, *, run=True):
    task = runtime.accept(
        SimpleNamespace(
            user_id=user,
            session_id=f"conv-{user}",
            space_ids=["test"],
            messages=[{"message_id": user, "role": "user", "content": content}],
        )
    )
    if run:
        _drain(runtime)
    return task


def test_accepted_messages_wait_in_add_jobs_for_a_worker(store, project_db):
    runtime = _runtime(store, project_db, Mock())
    accepted = runtime.accept(
        SimpleNamespace(
            project_id="project",
            user_id="member",
            space_ids=["test"],
            messages=[{"role": "user", "content": "We use the new API."}],
        )
    )
    assert accepted["status"] == "running"
    # The project item of the Add response: no memory_view key (the caller asked for it).
    assert set(accepted) == {"success", "task_id", "status"}
    assert runtime.status(accepted["task_id"], "other") is None
    assert runtime.status(accepted["task_id"], "member")["status"] == "running"
    (job,) = project_db.get_task_jobs(accepted["task_id"])
    assert (int(job.stage), job.outcome.value) == (1, "pending")  # closed: no conversation id
    assert store.load_episode(job.episode_id)["messages"][0]["content"] == "We use the new API."


def test_workers_and_timer_run_the_pipeline_in_the_background(store):
    """A sync Add waits for the Workers; the timer closes due Episodes; stop leaves no thread."""
    hub = model_hub()
    hub.write.return_value = {"episode_summary": "", "drafts": []}
    # One connection per Worker thread in a stage transaction, plus the timer and requests.
    project_db = project_db_on(os.environ["PG_TEST_DSN"], store.schema_name, maxconn=12)
    runtime = _runtime(store, project_db, hub, worker=True, scan_seconds=1)
    runtime.start()
    try:
        sync = runtime.accept(
            SimpleNamespace(user_id="member", space_ids=["test"], async_mode="sync",
                            messages=[{"role": "user", "content": "Weekly review stays."}])
        )  # fmt: skip
        # async_mode is ignored: the request returns at once and the Workers finish it.
        assert (sync["status"], sync["success"]) == ("running", True)
        assert "memory_view" not in sync
        deadline = time.monotonic() + budget(10)
        while runtime.status(sync["task_id"], "member")["status"] != "completed":
            assert time.monotonic() < deadline, "the Workers did not finish the Add"
            time.sleep(0.05)
        task = _add(runtime, "alice", "Open conversation.", run=False)["task_id"]
        # Still open (stage 0): get/status reads the stage, so the Task is completed until S1.
        assert runtime.status(task, "alice")["status"] == "completed"
        with store.transaction() as cur:
            cur.execute("UPDATE add_jobs SET close_due_time = now() WHERE stage = 0")
        deadline = time.monotonic() + budget(10)
        while runtime.status(task, "alice")["memory_views"]["project"]["open_episode_messages"]:
            assert time.monotonic() < deadline, "the timer did not close the due Episode"
            time.sleep(0.05)
        (job,) = project_db.get_task_jobs(task)
        assert store.load_episode(job.episode_id)["close_reason"] == "idle"
    finally:
        runtime.stop()
        project_db.close()
    assert not [t for t in threading.enumerate() if t.name.startswith("project-add-")]


def test_flush_closes_open_episodes_and_forms_the_tail_batch(store, project_db):
    runtime = _runtime(store, project_db, _staging_hub())
    _add(runtime, "alice", "Pool size is 8 connections.", run=False)
    _add(runtime, "bob", "Keep the pool at 8 connections per worker.", run=False)

    first = runtime.flush("test")
    assert len(first["closed_episode_ids"]) == 2
    assert first["formation"]["reason"] == "EPISODES_IN_FLIGHT"
    _drain(runtime)
    assert len(store.read_staged("test")) == 2

    second = runtime.flush("test")
    assert second["pending_episode_ids"] == []
    formation = second["formation"]
    assert formation["ran"] is True and "formation_version" not in formation
    (topic,) = store.read_topics("test")
    assert formation["created_topic_ids"] == [topic["id"]]
    assert sorted(formation["moved"].values()) == [topic["id"], topic["id"]]
    assert store.read_staged("test") == []
    assert len(topic["decisions"]) >= 1
    assert second["staged_remaining"] == 0
    assert runtime.flush("test")["formation"]["reason"] == "NO_STAGED"


@pytest.mark.parametrize("wait_seconds", [0, 5])
def test_flush_publishes_ready_episodes_while_s4_is_pending(
    store, project_db, monkeypatch, wait_seconds
):
    from memos.project_memory import add_runtime

    hub = _staging_hub()
    runtime = _runtime(store, project_db, hub, formation_count=20)
    tasks = {}
    for i in range(11):
        user = f"worker-{i}"
        tasks[user] = _add(runtime, user, f"Worker {i} uses {i + 5} pool connections.", run=False)[
            "task_id"
        ]
    ready = set(runtime.acceptance.close_open("test"))
    assert _drain(runtime) == 44
    assert len(ready) == store.staged_count("test") == 11

    late = _add(runtime, "late", "Reserve two connections for health checks.", run=False)
    (pending,) = runtime.acceptance.close_open("test")
    assert drain(project_db, runtime.steps[:3]) == 3
    assert store.load_episode(pending)["stage"] == 4

    # A caller's wait budget must never delay work that can already run.
    clock = Mock(wraps=time)
    clock.sleep.side_effect = AssertionError("waited for an unrelated Episode")
    monkeypatch.setattr(add_runtime, "time", clock)
    result = runtime.flush("test", wait_seconds=wait_seconds)
    assert result["pending_episode_ids"] == [pending]
    assert result["formation"]["ran"], result
    assert set(result["formation"]["moved"]) == ready
    assert result["staged_remaining"] == 0
    (topic,) = project_db.list_topics("test", published_only=True, preview_size=20).items
    assert len(topic.decisions) == 11
    for user, task in tasks.items():
        assert runtime.status(task, user)["memory_views"]["project"]["memory_ids"] == [topic.id]
    assert runtime.status(late["task_id"], "late")["status"] == "running"
    assert store.load_episode(pending)["stage"] == 4

    assert _drain(runtime) == 1
    tail = runtime.flush("test")
    assert tail["pending_episode_ids"] == []
    assert set(tail["formation"]["moved"]) == {pending}
    assert tail["staged_remaining"] == 0
    assert runtime.flush("test")["formation"]["reason"] == "NO_STAGED"


def test_flush_wait_stops_at_first_ready_episode(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime

    runtime = _runtime(store, project_db, _staging_hub())
    _add(runtime, "first", "Use the first pool.", run=False)
    _add(runtime, "late", "Use the second pool.", run=False)

    def finish_one(_seconds):
        _drain(runtime)
        runtime.acceptance.close_open("test", "conv-late")

    clock = Mock(wraps=time)
    clock.sleep.side_effect = finish_one
    monkeypatch.setattr(add_runtime, "time", clock)
    result = runtime.flush("test", "conv-first", wait_seconds=5)
    clock.sleep.assert_called_once()
    assert result["formation"]["ran"]
    assert set(result["formation"]["moved"]) == set(result["closed_episode_ids"])
    assert len(result["pending_episode_ids"]) == 1
    assert result["staged_remaining"] == 0


def test_flush_bounds_staged_reads_and_leaves_concurrent_completions_for_next_snapshot(
    store, project_db, monkeypatch
):
    from memos.project_memory import add_runtime

    monkeypatch.setattr(add_runtime, "FORMATION_BATCH_SIZE", 1)
    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub)
    ready = {ep["id"] for ep in store.read_staged("test")}
    reads = []
    read_staged = store.read_staged

    def read(*args, **kwargs):
        rows = read_staged(*args, **kwargs)
        reads.append([ep["id"] for ep in rows])
        return rows

    write = hub.write.side_effect

    def finish_during_first_batch(scope, prompt, inputs):
        if scope == "episode.formation" and len(reads) == 1:
            _add(runtime, "late", "Allow a separate admin pool.", run=False)
            runtime.acceptance.close_open("test")
            _drain(runtime)
        return write(scope, prompt, inputs)

    monkeypatch.setattr(store, "read_staged", read)
    hub.write.side_effect = finish_during_first_batch
    result = runtime.flush("test")
    assert list(map(len, reads)) == [1, 1]
    assert set(result["formation"]["moved"]) == ready
    (created,) = result["formation"]["created_topic_ids"]
    assert set(result["formation"]["moved"].values()) == {created}
    assert result["staged_remaining"] == 1
    assert runtime.flush("test")["staged_remaining"] == 0


@pytest.mark.parametrize("keep_first_page", [False, True])
def test_flush_visits_each_ready_episode_once_across_pages(store, project_db, keep_first_page):
    hub = _staging_hub()
    runtime = _runtime(store, project_db, hub)
    for i in range(52):
        _add(runtime, f"user-{i}", f"Pool {i} needs {i + 3} connections.", run=False)
    ready = set(runtime.acceptance.close_open("test"))
    assert drain(project_db, runtime.steps, limit=220) == 208
    assert len(ready) == store.staged_count("test") == 52

    write = hub.write.side_effect
    batches = []

    def record(scope, prompt, inputs):
        if scope == "episode.formation":
            batches.append({ep["id"] for ep in inputs["episodes"]})
            if keep_first_page and len(batches) == 1:
                return {
                    "clusters": [],
                    "remain_staged": [
                        {"episode_id": eid, "reason": "ambiguous"} for eid in batches[0]
                    ],
                }
            response = write(scope, prompt, {**inputs, "existing_topics": []})
            response["clusters"][0]["name"] = f"Pool settings {len(batches)}"
            return response
        return write(scope, prompt, inputs)

    hub.write.side_effect = record
    result = runtime.flush("test")
    formation = result["formation"]
    assert formation["ran"], result
    assert list(map(len, batches)) == [12, 12, 12, 12, 4]
    assert set().union(*batches) == ready
    kept = batches[0] if keep_first_page else set()
    assert set(formation["moved"]) == ready - kept
    assert formation["staged"] == len(ready)
    assert result["staged_remaining"] == len(kept)
    assert {ep["id"] for ep in store.read_staged("test")} == kept
    assert all(ep["staged_attempts"] == 0 for ep in store.read_staged("test"))
    published = project_db.list_topics("test", published_only=True, preview_size=60).items
    assert set(formation["created_topic_ids"]) == {topic.id for topic in published}
    assert sum(len(topic.decisions) for topic in published) == len(ready - kept)


def test_flush_reports_committed_page_if_next_page_fails(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime

    monkeypatch.setattr(add_runtime, "FORMATION_BATCH_SIZE", 2)
    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub)
    _add(runtime, "third", "Use a ten second timeout.", run=False)
    runtime.acceptance.close_open("test")
    _drain(runtime)
    ready = {ep["id"] for ep in store.read_staged("test")}
    write = hub.write.side_effect

    def fail_tail(scope, prompt, inputs):
        if scope == "episode.formation" and len(inputs["episodes"]) == 1:
            raise ModelError("unavailable")
        return write(scope, prompt, inputs)

    hub.write.side_effect = fail_tail
    result = runtime.flush("test")
    partial = result["formation"]
    assert not partial["ran"] and partial["reason"] == "FORMATION_MODEL_UNAVAILABLE"
    assert len(partial["moved"]) == 2
    assert result["staged_remaining"] == 1
    assert project_db.list_topics("test", published_only=True).total == 1
    hub.write.side_effect = write
    retry = runtime.flush("test")
    assert set(retry["formation"]["moved"]) == ready - set(partial["moved"])
    assert retry["staged_remaining"] == 0


def test_flush_resumes_unreceipted_plan_then_forms_new_backlog(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime

    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub)
    ready = {ep["id"] for ep in store.read_staged("test")}
    with monkeypatch.context() as patch:
        patch.setattr(entry_publish, "_finish", Mock(side_effect=ConnectionError))
        assert runtime.flush("test")["formation"]["reason"] == "STORE_UNAVAILABLE"
    assert project_db.list_topics("test").total == 1
    (published,) = project_db.list_topics("test", published_only=True).items
    assert published.topic_summary and published.topic_description
    assert all(not store.load_episode(eid)["receipt_topic_ids"] for eid in ready)

    _add(runtime, "third", "Set a timeout for new connections.", run=False)
    ready.update(runtime.acceptance.close_open("test"))
    _drain(runtime)
    _add(runtime, "pending", "Reserve one slot for admin access.", run=False)
    result = runtime.flush("test")
    assert result["pending_episode_ids"] == result["closed_episode_ids"]
    assert len(result["pending_episode_ids"]) == 1
    assert result["formation"]["ran"], result
    assert set(result["formation"]["moved"]) == ready
    assert result["staged_remaining"] == 0
    assert not add_runtime.pending_formation_plans(store, "test")
    published = project_db.list_topics("test", published_only=True).items
    assert sum(len(topic.decisions) for topic in published) == 3
    assert [c.args[0] for c in hub.write.call_args_list].count("episode.formation") == 2


def test_generated_env_leaves_formation_defaults_to_runtime():
    script = Path(__file__).resolve().parents[2] / "docker/project-memory/make_env.py"
    generator = runpy.run_path(str(script))
    rendered = generator["render"](dict.fromkeys(generator["FROM_SOURCE"], "example"))
    settings = dotenv_values(stream=StringIO(rendered), interpolate=False)
    assert "PROJECT_MEMORY_FORMATION_COUNT" not in settings
    assert "PROJECT_MEMORY_FORMATION_INTERVAL" not in settings


def test_formation_defaults_and_overrides(monkeypatch):
    monkeypatch.delenv("PROJECT_MEMORY_FORMATION_COUNT", raising=False)
    monkeypatch.delenv("PROJECT_MEMORY_FORMATION_INTERVAL", raising=False)
    settings = RuntimeSettings.from_env()
    assert (settings.formation_count, settings.formation_interval) == (5, 1800)
    monkeypatch.setenv("PROJECT_MEMORY_FORMATION_COUNT", "1")
    monkeypatch.setenv("PROJECT_MEMORY_FORMATION_INTERVAL", "600")
    settings = RuntimeSettings.from_env()
    assert (settings.formation_count, settings.formation_interval) == (1, 600)


def test_first_staged_episode_can_publish_on_the_next_scan(store, project_db):
    runtime = _runtime(store, project_db, _staging_hub())
    _add(runtime, "alice", "Pool size is 8 connections.", run=False)
    runtime.acceptance.close_open("test")
    _drain(runtime)
    assert store.staged_count("test") == 1
    (formed,) = runtime.form_due_spaces()
    (topic,) = project_db.list_topics("test", published_only=True).items
    assert formed["created_topic_ids"] == [topic.id]
    assert store.staged_count("test") == 0


def _seed_participation(store, users, count):
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO topics (id, space_id, topic_name, topic_summary, topic_description,
                                   first_chat_time, last_chat_time, sources)
               SELECT 't' || i, 'test', 'Report ' || i, 'Report', '', now(), now(),
                      jsonb_build_array(jsonb_build_object('user_ids', %s::text[]))
               FROM generate_series(1, %s) i""",
            (users, count),
        )


def test_formation_uses_new_staged_arrivals_across_workers(store, project_db):
    _seed_participation(store, [f"user-{i}" for i in range(17)], 25)
    hub = _staging_hub(cluster=False)
    runtime = _runtime(store, project_db, hub)

    def stage(start, end):
        for i in range(start, end):
            _add(runtime, f"user-{i}", f"Set the pool size to {i + 1}.", run=False)
        runtime.acceptance.close_open("test")
        _drain(runtime)

    # No cluster is also a completed attempt. Its remaining drafts are retries.
    stage(0, 1)
    assert runtime.form_space("test")["ran"]
    stage(1, 2)
    assert _runtime(store, project_db, hub).form_space("test")["reason"] == "NOT_DUE"
    stage(2, 3)
    assert runtime.form_space("test")["reason"] == "NOT_DUE"
    stage(3, 7)
    assert runtime.form_space("test")["ran"]

    stage(7, 12)
    assert store.read_space("test")["staged_since_last_formation"] == 5
    assert runtime.form_space("test")["reason"] == "NOT_DUE"
    stage(12, 17)
    assert _runtime(store, project_db, hub).form_space("test")["ran"]
    # Six new records and six retries fit on the page. Only these lose their
    # awaiting flag. The rest still count towards the next trigger.
    assert store.read_space("test")["staged_since_last_formation"] == 4
    runtime.now = lambda: store.read_space("test")["last_formation_at"] + timedelta(hours=1)
    assert runtime.form_space("test")["ran"]
    assert store.read_space("test")["staged_since_last_formation"] == 0


def test_formation_volume_counts_filed_episodes_once_across_spaces(store, project_db):
    from memos.project_memory.add_algorithm import formation_due

    runtime = _runtime(store, project_db, _staging_hub())
    _add(runtime, "alice", "Pool size is 8 connections.", run=False)
    runtime.acceptance.close_open("test")
    _drain(runtime)
    assert runtime.form_space("test")["created_topic_ids"]
    assert store.staged_count("test") == 0
    with store.transaction() as cur:
        cur.execute("SELECT create_time FROM episodes WHERE space_id='test'")
        start = cur.fetchone()["create_time"]
        cur.execute("INSERT INTO spaces (id,space_name,project_id) VALUES ('other','O','project')")
        cur.execute(
            """INSERT INTO episodes(id,space_id,conversation_key,message_seq_start,
            message_seq_end,first_chat_time,last_chat_time,create_time)
            SELECT i::text,'test',i::text,1,1,now(),now(),%s + i * interval '6 minutes'
            FROM generate_series(1,15) i""",
            (start,),
        )
    assert store.recent_episode_count("other", start) == 0
    assert store.recent_episode_count("test", start) == 1
    # A mature Space receives one Episode every six minutes. Scan every minute,
    # including immediately after Formation. The usage window does not reset.
    space = {"formation_version": 10, "last_formation_at": start + timedelta(minutes=24)}
    staged = []
    triggered = []
    for minute in range(25, 85):
        now = start + timedelta(minutes=minute)
        if minute % 6 == 0:
            staged.append({"staged_at": now, "awaiting_formation": True})
        recent = store.recent_episode_count("test", now)
        assert recent == 5
        space["staged_since_last_formation"] = len(staged)
        if formation_due(
            space, staged, now, recent_episodes=recent, formation_count=5, formation_interval=1800
        ):
            triggered.append((minute, len(staged)))
            space["last_formation_at"] = now
            staged.clear()
    assert triggered == [(54, 5), (84, 5)]
    assert store.recent_episode_count("test", start + timedelta(minutes=120)) == 0


def test_quiet_space_retries_unclustered_episodes_only_after_the_interval(store, project_db):
    runtime = _runtime(store, project_db, _staging_hub(cluster=False))
    _add(runtime, "alice", "Pool size is 8 connections.", run=False)
    runtime.acceptance.close_open("test")
    _drain(runtime)
    (first,) = runtime.form_due_spaces()
    assert first["ran"] and not first["created_topic_ids"]
    last = store.read_space("test")["last_formation_at"]
    runtime = _runtime(store, project_db, _staging_hub())
    runtime.now = lambda: last + timedelta(seconds=1799)
    assert runtime.form_space("test")["reason"] == "NOT_DUE"
    runtime.now = lambda: last + timedelta(seconds=1800)
    (formed,) = runtime.form_due_spaces()
    assert formed["ran"] is True
    assert store.read_staged("test") == []


def _settled_runtime(store, project_db, hub, **settings):
    runtime = _runtime(store, project_db, hub, **settings)
    _add(runtime, "alice", "Pool size is 8 connections.", run=False)
    _add(runtime, "bob", "Keep the pool at 8 connections per worker.", run=False)
    runtime.flush("test")
    _drain(runtime)
    return runtime


def test_formation_counts_s4_completions_during_planning_in_next_batch(store, project_db):
    hub = _staging_hub(cluster=False)
    runtime = _settled_runtime(store, project_db, hub, formation_count=2)
    write = hub.write.side_effect
    batches = []

    def interleave(scope, prompt, inputs):
        if scope == "episode.formation":
            batches.append(len(inputs["episodes"]))
            if len(batches) == 1:
                for user in ("carol", "dan"):
                    _add(runtime, user, "Use a 30 second pool timeout.", run=False)
                runtime.acceptance.close_open("test")
                _drain(runtime)
        return write(scope, prompt, inputs)

    hub.write.side_effect = interleave
    assert runtime.form_space("test")["ran"]
    assert store.staged_count("test") == 4
    assert runtime.form_space("test")["ran"]
    assert batches == [2, 4]
    assert runtime.form_space("test")["reason"] == "NOT_DUE"


def test_forced_flush_does_not_age_unclustered_episodes(store, project_db):
    runtime = _settled_runtime(store, project_db, _staging_hub(cluster=False))
    for _ in range(4):
        result = runtime.flush("test")
        assert result["formation"]["ran"] is True
    staged = store.read_staged("test")
    assert len(staged) == 2 and {ep["staged_attempts"] for ep in staged} == {0}
    assert result["staged_remaining"] == 2


def test_failed_quiet_formation_waits_for_next_interval_but_flush_still_runs(store, project_db):
    runtime = _settled_runtime(
        store, project_db, _staging_hub(formation_error=True), formation_interval=3600
    )
    later = runtime.now() + timedelta(hours=2)
    runtime.now = lambda: later
    assert runtime.form_due_spaces() == []
    assert not runtime._backing_off("test")
    runtime.now = lambda: store.read_space("test")["last_formation_at"]
    assert runtime.form_space("test")["reason"] == "NOT_DUE"
    assert runtime.flush("test")["formation"]["reason"] == "FORMATION_MODEL_UNAVAILABLE"


def test_concurrent_formation_planning_is_skipped(store, project_db):
    runtime = _settled_runtime(store, project_db, _staging_hub())
    planning = runtime._formation_lock("test")
    with planning:
        assert runtime.flush("test")["formation"]["reason"] == "FORMATION_RUNNING"
    assert runtime.flush("test")["formation"]["ran"] is True


def test_formation_serializes_different_planning_owners_across_runtimes(
    store, project_db, monkeypatch
):
    from memos.project_memory.add_store import PostgresAddStore

    hub = _staging_hub()
    first = _settled_runtime(store, project_db, hub)
    peer_store = PostgresAddStore(
        {"schema_name": store.schema_name, "embedding_dimension": 3}, pool=project_db.pool
    )
    peer = _runtime(peer_store, project_db, _staging_hub())
    with store.transaction() as cur:
        cur.execute(
            "INSERT INTO spaces (id, space_name, project_id) VALUES ('other','O','project')"
        )
    # Background rotation and flush can select different first Episodes.
    staged = store.read_staged("test")
    monkeypatch.setattr(peer, "_formation_batches", lambda *a, **kw: iter([staged[::-1]]))
    write = hub.write.side_effect
    observed = []

    def compete(scope, prompt, inputs):
        if scope == "episode.formation":
            assert inputs["episodes"][0]["id"] != staged[-1]["id"]
            observed.append(peer.flush("test")["formation"])
            observed.append(_runtime(peer_store, project_db, hub).form_space("other"))
        return write(scope, prompt, inputs)

    hub.write.side_effect = compete
    result = first.flush("test")["formation"]
    assert observed[0] == {"space_id": "test", "ran": False, "reason": "FORMATION_RUNNING"}
    assert observed[1]["reason"] == "NO_STAGED"
    assert result["ran"] and len(store.read_topics("test")) == 1
    assert _runtime(peer_store, project_db, hub).form_space("test")["reason"] == "NO_STAGED"


def test_formation_holds_space_between_pages_and_releases_after_error(
    store, project_db, monkeypatch
):
    first = _settled_runtime(store, project_db, _staging_hub())
    peer = _runtime(store, project_db, _staging_hub())
    staged = store.read_staged("test")

    def pages(*args, **kwargs):
        yield staged[:1]
        assert peer.form_space("test", force=True)["reason"] == "FORMATION_RUNNING"
        raise ConnectionError("interrupted between pages")

    monkeypatch.setattr(first, "_formation_batches", pages)
    with pytest.raises(ConnectionError, match="between pages"):
        first.flush("test")
    assert peer.flush("test")["formation"]["ran"]


def test_quiet_scan_resumes_attached_formation_without_regrouping(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime

    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub)

    def interrupt(ctx, _plan):
        assert ctx.embedder is runtime.embedder
        raise ConnectionError("worker stopped after durable Topic assignment")

    with monkeypatch.context() as patch:
        patch.setattr(entry_publish, "_finish", interrupt)
        assert runtime.flush("test")["formation"]["reason"] == "STORE_UNAVAILABLE"
    # The moved Episodes stay staged: their receipt is written by the carrier's S4, which the
    # interruption skipped.
    assert store.staged_count("test") == 2
    assert len(add_runtime.pending_formation_plans(store, "test")) == 1
    assert len(store.read_topics("test")[0]["decisions"]) == 2

    (result,) = runtime.form_due_spaces()

    assert result["ran"] and result["created_topic_ids"] == [store.read_topics("test")[0]["id"]]
    assert len(store.read_topics("test")[0]["decisions"]) == 2
    # The carrier's S4 wrote the receipts: nothing is left staged.
    assert store.staged_count("test") == 0
    assert add_runtime.pending_formation_plans(store, "test") == []
    assert [call.args[0] for call in hub.write.call_args_list].count("episode.formation") == 1
    assert runtime.flush("test")["formation"]["reason"] == "NO_STAGED"


@pytest.mark.parametrize("by_count", [False, True])
def test_formation_preserves_unfiled_decision_ids(store, project_db, by_count):
    runtime = _runtime(store, project_db, _staging_hub(), formation_count=2 if by_count else 10)
    reader = RetrievalStore(project_db)
    scope = Scope(None, ("test",))

    def add(user, text):
        task = runtime.accept(
            SimpleNamespace(
                user_id=user,
                space_ids=["test"],
                messages=[{"message_id": user, "role": "user", "content": text}],
            )
        )
        _drain(runtime)
        assert runtime.status(task["task_id"], user)["status"] == "running"

    def decisions():
        hits, _ = reader.recall(scope, "pool", None, None, 10, 0)
        return [h.data for hit in hits for h in (hit, *hit.entries) if h.group == "decisions"]

    add("alice", "We set the connection pool size to 8.")
    (original,) = decisions()
    assert original["topic_ids"] == []
    key = original["id"]
    if not by_count:
        # Simulate a row staged before the switch to Space-based IDs.
        from memos.project_dbs.postgres_writer import stable_entry_id
        from memos.project_memory.add_merge import unfiled_topic_id

        with store.transaction() as cur:
            cur.execute("SELECT drafts FROM add_jobs WHERE drafts <> '[]'::jsonb")
            (draft,) = cur.fetchone()["drafts"]
            prior = stable_entry_id("decision", f"{unfiled_topic_id('test')}:{draft['draft_id']}")
            cur.execute(
                "UPDATE project_entries SET id=%s, extra=extra - 'decision_mode' - 'origin_draft_id' WHERE id=%s",
                (prior, key),
            )
            key = prior
    created = project_db.get_entry(key).create_time
    assert reader.get(scope, key)["content"] == original["content"]
    add("bob", "Use a 30 second pool timeout.")
    if by_count:
        assert runtime.form_due_spaces()
    else:
        assert runtime.flush("test")["formation"]["ran"]
    (topic,) = store.read_topics("test")
    assert len(topic["decisions"]) == 2
    assert {d["content"]: d["id"] for d in decisions()}[original["content"]] == key
    assert project_db.get_entry(key).create_time == created
    assert reader.get(scope, key)["topic_ids"] == [topic["id"]]
    assert topic["timeline"] == []


def test_formation_preserves_the_already_joined_staged_decision(store, project_db):
    hub = _staging_hub()
    base = hub.write.side_effect

    def join(scope, prompt, inputs):
        if scope == "dec.status":
            return status_reply(inputs, "join")
        return base(scope, prompt, inputs)

    hub.write.side_effect = join
    runtime = _settled_runtime(store, project_db, hub)
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT id FROM project_entries WHERE entry_type='decision' AND topic_ids='{}'")
        keys = [r["id"] for r in cur.fetchall()]
    assert len(keys) == 1
    assert runtime.flush("test")["formation"]["ran"]
    (topic,) = store.read_topics("test")
    (decision,) = topic["decisions"]
    assert decision["id"] in keys
    assert set(decision["user_ids"]) == {"alice", "bob"}
    assert {project_db.get_entry(key).id for key in keys} == {decision["id"]}
    project_db.delete_topics([topic["id"]])
    assert all(project_db.get_entry(key) is None for key in keys)


def test_formation_reuses_topic_and_preserves_conflicting_decision(store, project_db):
    """Formation attaches a staged disagreement and writes both users' positions."""
    original = "We set the connection pool size to 8."
    conflict = "I confirm the connection pool size should be 16."
    hub = model_hub()

    pending = []

    def write(scope, _prompt, inputs):
        if scope == "episode.summary" or scope.startswith("episode.extract."):
            (message,) = inputs["episode"]
            return extract_reply(
                scope,
                {
                    "episode_summary": message["content"],
                    "drafts": [{"kind": "decision", "message_id": message["id"],
                                "quote": message["content"], "content": message["content"]}],
                },
            )  # fmt: skip
        if scope == "episode.assign":
            return _confirmed(pending.pop()) if pending else {"attachments": []}
        if scope == "episode.formation":
            target = next(iter(inputs["existing_topics"]), None)
            pool = [ep["id"] for ep in inputs["episodes"] if "pool" in ep["summary"]]
            if target:
                pending.extend([target["id"]] * len(pool))
                return {
                    "clusters": [],
                    "remain_staged": [
                        {
                            "episode_id": ep["id"],
                            "reason": "existing_work" if ep["id"] in pool else "ambiguous",
                        }
                        for ep in inputs["episodes"]
                    ],
                }
            assignment = {
                "name": "Connection pool",
                "deliverable": "Connection pool sizing",
                "independently_deliverable": True,
                "affects_existing_decisions": False,
            }
            return {
                "clusters": [{"episode_ids": [eid], **assignment} for eid in pool],
                "remain_staged": [
                    {"episode_id": ep["id"], "reason": "ambiguous"}
                    for ep in inputs["episodes"]
                    if ep["id"] not in pool
                ],
            }
        if scope == "episode.metadata":
            return {
                "summary": "Connection pool",
                "description": "当前做法：Use a shared pool.\n\n当前进展：Connection pool sizing",
            }
        if scope == "dec.status":
            if inputs["new_decisions"][0]["content"] != conflict:
                return status_reply(inputs)
            root = next(row for row in inputs["existing_decisions"] if row["content"] == original)
            return status_reply({**inputs, "existing_decisions": [root]}, "conflict")
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write
    seed = _runtime(store, project_db, hub, formation_count=1)
    runtime = _runtime(store, project_db, hub, formation_count=2)
    for worker, user, content in ((seed, "owner", original), (runtime, "member", conflict)):
        task = worker.accept(
            SimpleNamespace(user_id=user, space_ids=["test"],
                            messages=[{"message_id": user, "role": "user", "content": content}])
        )["task_id"]  # fmt: skip
        _drain(worker)
        assert worker.status(task, user)["status"] == "running"
        if worker is seed:
            assert seed.form_due_spaces()
            (topic_before,) = store.read_topics("test")
    (old,) = store.read_staged("test")
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT id FROM project_entries WHERE entry_type='decision' AND topic_ids='{}'")
        (staged,) = cur.fetchall()
    runtime.accept(
        SimpleNamespace(user_id="organizer", space_ids=["test"],
                        messages=[{"message_id": "organizer", "role": "user",
                                   "content": "The release announcement is approved."}])
    )  # fmt: skip
    _drain(runtime)
    assert runtime.form_due_spaces()

    (topic_after,) = store.read_topics("test")
    assert topic_after["id"] == topic_before["id"]
    # Entry lanes alone leave the version alone; the repeated overview bumps nothing either.
    assert topic_after["version"] == topic_before["version"]
    decision = next(row for row in topic_after["decisions"] if row["content"] == original)
    assert decision["id"] == topic_before["decisions"][0]["id"]
    assert (decision["content"], decision["user_ids"]) == (original, ["owner"])
    assert decision["sources"][0]["message_id"] == "owner"
    assert decision["history"] == []
    (dissent,) = decision["conflicts"]
    assert (dissent["content"], dissent["user_ids"]) == (conflict, ["member"])
    # A conflict child row carries the one statement behind it.
    assert dissent["source"]["message_id"] == "member"
    assert dissent["source"]["quote"] == conflict

    detail = RetrievalStore(project_db).get(Scope(None, None), decision["id"])
    assert detail is not None
    (public_conflict,) = detail["conflicts"]
    assert public_conflict["sources"][0]["message_id"] == "member"
    assert public_conflict["sources"][0]["quote"] == conflict
    own = RetrievalStore(project_db).get(Scope(None, None), staged["id"])
    assert own["id"] == public_conflict["id"] == staged["id"]
    assert own["parent_decision_id"] == decision["id"] and own["status"] == "conflict"
    assert (own["content"], own["user_ids"]) == (conflict, ["member"])
    assert own["sources"] == public_conflict["sources"]
    assert own["topic_ids"] == [topic_before["id"]]
    assert RetrievalStore(project_db).get(Scope(None, ("other",)), staged["id"]) is None
    moved = store.load_episode(old["id"])
    assert (moved["staged_status"], moved["moved_to_topic_id"]) == ("moved", topic_before["id"])
    assert moved["topic_ids"] == [topic_before["id"]]

    # Formation must not run another judgment for the staged conflict.
    assert sum(c.args[0] == "dec.status" for c in hub.write.call_args_list) == 3


def test_stage3_only_assigns_and_stage4_updates_the_overview(store, project_db):
    hub = _staging_hub()
    runtime = _runtime(store, project_db, hub, formation_count=1)
    _add(runtime, "seed", "Use eight pool connections.", run=False)
    runtime.acceptance.close_open("test")
    _drain(runtime)
    assert runtime.form_due_spaces()
    (seed,) = store.read_topics("test")
    base = hub.write.side_effect

    def write(scope, prompt, inputs):
        if scope == "episode.assign":
            return {
                "attachments": [
                    {
                        "topic_id": seed["id"],
                        "same_deliverable": True,
                        "relationship": "same_work",
                        "independently_deliverable": False,
                        "affects_existing_decisions": True,
                        "positive_basis": "same_goal",
                    }
                ]
            }
        if scope == "episode.metadata":
            return {
                "summary": "Updated pool",
                "description": "当前做法：Use a shared pool.\n\n当前进展：Updated sizing",
            }
        return base(scope, prompt, inputs)

    hub.write.side_effect = write
    task = _add(runtime, "alice", "Limit per-worker connections to eight.", run=False)["task_id"]
    runtime.flush("test")
    s1, s2, s3, s4 = runtime.steps
    drain(project_db, [s1, s2, s3])
    (topic,) = store.read_topics("test")
    assert topic["topic_summary"] == "Connection pool" and len(topic["decisions"]) == 1
    carriers = [
        ep for eid in store.unfinished_episode_ids("test")
        if (ep := store.load_episode(eid))["topic_plan"]
    ]  # fmt: skip
    (assignment,) = carriers[0]["topic_plan"]["assignments"]
    assert "metadata" not in assignment
    assert sum(c.args[0] == "episode.metadata" for c in hub.write.call_args_list) == 2
    assert runtime.status(task, "alice")["status"] == "running"
    drain(project_db, [s4])
    assert runtime.status(task, "alice")["status"] == "completed"
    (topic,) = store.read_topics("test")
    assert topic["topic_summary"] == "Updated pool" and len(topic["decisions"]) == 2


def _image_request(user="member"):
    return SimpleNamespace(
        user_id=user,
        space_ids=["test"],
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Is this latency fine?"},
                    {"type": "image_url", "image_url": {"url": "https://cdn.example/p95.png"}},
                ],
            }
        ],
    )


def _image_status(store):
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT attachment->>'status' AS status FROM messages WHERE attachment IS NOT NULL"
        )
        return cur.fetchone()["status"]


def test_attachments_parse_in_the_background_after_acceptance(store, project_db):
    seen = []
    runtime = EpisodeAddRuntime(
        store, Mock(), project_db, RuntimeSettings(),
        queue_settings=QueueSettings(worker=False),
        image_parser=lambda url, context: seen.append((url, context)) or "A latency chart",
    )  # fmt: skip
    accepted = runtime.accept(_image_request())
    runtime.attachments.close(wait=True)
    assert accepted["status"] == "running"
    assert seen == [("https://cdn.example/p95.png", "Is this latency fine?")]
    assert _image_status(store) == "done"


@pytest.mark.parametrize(
    "part",
    [
        {"type": "image_url", "image_url": {"url": "https://cdn.example/p95.png"}},
        {"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}},
        {
            "type": "file",
            "file": {"file_data": "https://cdn.example/p95.pdf", "filename": "p95.pdf"},
        },
    ],
    ids=["image-url", "image-base64", "pdf-url"],
)
def test_multimodal_add_completes_when_recalled_topic_has_legacy_experience(
    store, project_db, part
):
    from memos.project_dbs.item import TopicChangeSet
    from memos.project_memory.add_layout import topic_create
    from tests.project_memory.test_add_layout import AT, TOPIC

    # Seed a matching Topic, then simulate a card written before the field rename.
    topic = topic_create(
        {"topic_name": "Connection pool sizing", "experiences": TOPIC["experiences"]}
    )
    with store.transaction() as cur:
        project_db.apply_changes(
            cur, TopicChangeSet(space_id="test", accept_time=AT, creates=[topic])
        )
        cur.execute(
            """UPDATE project_entries SET extra = jsonb_set(extra, '{card}',
                   '{"task_intent":"size pool","problem":"latency","principle":"measure p95"}'::jsonb)
               WHERE entry_type = 'experience'"""
        )
        assert cur.rowcount == 1

    hub = _staging_hub()
    runtime = EpisodeAddRuntime(
        store,
        hub,
        project_db,
        RuntimeSettings(),
        queue_settings=QueueSettings(worker=False),
        image_parser=lambda url, context: "Latency chart",
        file_parser=lambda url, name: ("Latency report", [{"page": 1}]),
    )
    request = _image_request()
    request.messages[0]["content"] = [{"type": "text", "text": "Use eight pool connections."}, part]
    task = runtime.accept(request)
    runtime.attachments.close(wait=True)
    assert _image_status(store) == "done"
    _drain(runtime)

    # Without a candidate, the worker can finish without ever loading the old card.
    assert any(call.args[0] == "episode.assign" for call in hub.write.call_args_list)
    assert runtime.status(task["task_id"], "member")["status"] == "running"
    assert runtime.form_space("test", force=True)["ran"]
    assert runtime.status(task["task_id"], "member")["status"] == "completed"


@pytest.mark.parametrize("body", ["Is this latency fine?", "Hi"])
def test_extraction_first_parses_attachments_still_pending(store, project_db, body):
    hub = model_hub()
    hub.judge.side_effect = lambda scope, state, questions: {
        key: Answer(key, "no") for key in questions
    }
    episodes = []

    def write(scope, _prompt, inputs):
        if not (scope == "episode.summary" or scope.startswith("episode.extract.")):
            return {"action": "stage"}
        episodes.append(inputs)
        (message,) = inputs["episode"]
        return extract_reply(
            scope,
            {
                "episode_summary": "Latency chart reviewed",
                "drafts": [
                    {
                        "kind": "timeline",
                        "content": "Reviewed a p95 latency chart.",
                        "message_id": message["id"],
                        "quote": "Reviewed a p95 latency chart.",
                        "source_path": "/attachments/0/text",
                    }
                ],
            },
        )

    hub.write.side_effect = write
    runtime = EpisodeAddRuntime(
        store, hub, project_db, RuntimeSettings(),
        queue_settings=QueueSettings(worker=False),
        image_parser=lambda url, context: "Reviewed a p95 latency chart.",
    )  # fmt: skip
    runtime.attachments.submit = lambda *args: None  # the background parse never ran
    request = _image_request()
    request.messages[0]["content"][0]["text"] = body
    runtime.accept(request)
    assert _image_status(store) == "pending"
    _drain(runtime)
    assert _image_status(store) == "done"
    # The description parsed at the start of S2 is extraction input and a citable source.
    (sent,) = episodes[0]["episode"]
    assert sent["attachments"] == [
        {
            "source_path": "/attachments/0/text",
            "name": "image",
            "text": "Reviewed a p95 latency chart.",
        }
    ]
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT drafts FROM add_jobs")
        (draft,) = cur.fetchone()["drafts"]
    assert draft["source_refs"][0]["source_path"] == "/attachments/0/text"


def test_greeting_with_inline_release_notes_reaches_timeline(store, project_db):
    hub = _staging_hub()
    base = hub.write.side_effect
    facts = ["CSV export shipped.", "PDF export shipped."]
    prefix = "# Release notes\n"

    def write(scope, prompt, inputs):
        if scope == "episode.summary":
            return {"episode_summary": "CSV and PDF exports shipped."}
        if not scope.startswith("episode.extract."):
            return base(scope, prompt, inputs)
        drafts = []
        for message in inputs["episode"]:
            (attachment,) = message["attachments"]
            fact = attachment["text"].splitlines()[-1]
            drafts.append(
                {
                    "kind": "timeline",
                    "message_id": message["id"],
                    "quote": fact,
                    "content": fact,
                    "source_path": attachment["source_path"],
                }
            )
        return extract_reply(scope, {"drafts": drafts})

    hub.write.side_effect = write
    hub.judge.side_effect = lambda scope, state, questions: {
        key: Answer(key, "yes" if scope == "episode.chatter" else "no") for key in questions
    }
    runtime = _runtime(store, project_db, hub, formation_count=1)
    task = runtime.accept(
        SimpleNamespace(
            user_id="member",
            session_id="releases",
            space_ids=["test"],
            messages=[
                {
                    "message_id": str(i),
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "Hi"},
                        {
                            "type": "file",
                            "file": {"filename": "release.md", "file_data": prefix + fact},
                        },
                    ],
                }
                for i, fact in enumerate(facts)
            ],
        )
    )
    runtime.acceptance.close_open("test")
    _drain(runtime)
    assert runtime.status(task["task_id"], "member")["status"] == "running"
    runtime.form_due_spaces()
    (topic,) = store.read_topics("test")
    assert [entry["content"] for entry in topic["timeline"]] == facts
    for i, entry in enumerate(topic["timeline"]):
        (ref,) = entry["source_refs"]
        assert ref == {
            "source_path": "/attachments/0/text",
            "message_id": str(i),
            "start": len(prefix),
            "end": len(prefix + facts[i]),
        }


def test_personal_only_content_skips_the_project_path(store):
    """memory_content / doc_path without role messages leave project memory out, without 422."""
    project_db = project_db_on(os.environ["PG_TEST_DSN"], store.schema_name)
    runtime = _runtime(store, project_db, Mock())
    result = runtime.accept(
        SimpleNamespace(user_id="member", space_ids=["test"], task_id="t-personal",
                        memory_content="Personal note.", doc_path=None,
                        messages=[{"type": "text", "text": "Personal note."}])
    )  # fmt: skip
    assert result == {"success": True, "task_id": "t-personal", "status": "completed"}
    with store.transaction() as cur:
        cur.execute("SELECT count(*) AS n FROM add_jobs WHERE 't-personal' = ANY(task_ids)")
        assert cur.fetchone()["n"] == 0


def test_experience_extra_budget_is_independent(monkeypatch):
    assert RuntimeSettings().experience_extra_budget == 2048
    monkeypatch.setenv("PROJECT_MEMORY_INPUT_BUDGET", "864")
    monkeypatch.setenv("PROJECT_MEMORY_EXPERIENCE_EXTRA_BUDGET", "73")
    runtime = EpisodeAddRuntime(Mock(), Mock(), Mock())
    assert runtime.context.input_budget == 864
    assert runtime.context.experience_extra_budget == 73


@pytest.mark.parametrize("failure", ["merge", "prepare"])
def test_formation_isolates_poison_episode_and_continues_in_same_scan(
    store, project_db, monkeypatch, failure
):
    from memos.project_memory import add_runtime

    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub, formation_count=1)
    first, bad = [e["id"] for e in store.read_staged("test", background=True)]
    if failure == "prepare":
        first, bad = bad, first
    merge = entry_publish._finish
    seen = []

    def prepare(ctx, plan):
        if plan.get("formation"):
            ids = [ep["id"] for a in plan["assignments"] for ep in a["episodes"]]
            seen.append(ids)
            if bad in ids:
                if failure == "prepare":
                    raise ValueError("invalid draft")
                raise ModelError("cannot process this input")
        return merge(ctx, plan)

    monkeypatch.setattr(entry_publish, "_finish", prepare)
    for _ in range(2):
        assert not _runtime(store, project_db, hub, formation_count=1).form_space("test")["ran"]
    result = _runtime(store, project_db, hub, formation_count=1).form_space("test")
    assert result["ran"] and set(result["moved"]) == {first}
    assert store.load_episode(first)["receipt_topic_ids"]
    assert not store.load_episode(bad)["receipt_topic_ids"]
    assert sum(bad in ids for ids in seen) == 3

    # An exhausted item cannot take the only slot in a later batch or block a new plan.
    monkeypatch.setattr(add_runtime, "FORMATION_BATCH_SIZE", 1)
    _add(runtime, "third", "Set a timeout for new connections.", run=False)
    (third,) = runtime.acceptance.close_open("test")
    _drain(runtime)
    result = _runtime(store, project_db, hub, formation_count=1).form_space("test")
    assert result["ran"] and set(result["moved"]) == {third}
    assert sum(bad in ids for ids in seen) == 3
    assert store.load_episode(bad)["stage"] == 5


def test_formation_budget_survives_restarts_and_force_can_resume(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime
    from memos.project_memory.judge import ModelError

    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub)
    calls = []

    def bad(*args, **kwargs):
        calls.append(True)
        raise ModelError("provider payload")

    with monkeypatch.context() as patch:
        patch.setattr(entry_publish, "_finish", bad)
        for i in range(5):
            result = _runtime(store, project_db, hub).form_space("test", force=i == 0)
            assert not result["ran"] and result["reason"] == "MODEL_CALL_FAILED"
        # Two joint attempts, then one isolated final attempt per member.
        assert len(calls) == 4
        plans = add_runtime.pending_formation_plans(store, "test")
        assert len(plans) == 2
        for plan in plans:
            owner = store.load_episode(plan["attachment"]["owner"])
            assert owner["stage"] == 5
            progress = owner["organize_result"]["formation_run"]
            assert progress["failures"] == 3 and "provider payload" not in str(progress)
    assert len(runtime.flush("test")["formation"]["moved"]) == 2
    assert not add_runtime.pending_formation_plans(store, "test")


def test_failed_batch_survives_restarts_and_is_retried_next_interval(store, project_db):
    hub = _staging_hub(formation_error=True)
    runtime = _settled_runtime(store, project_db, hub, formation_count=2)
    for i in range(4):
        result = runtime.form_space("test")
        assert result["reason"] == "FORMATION_MODEL_UNAVAILABLE"
        assert result["deferred"]
        assert [ep["staged_attempts"] for ep in store.read_staged("test")] == [i + 1] * 2
        runtime = _runtime(store, project_db, hub, formation_count=2)
        assert runtime.form_space("test")["reason"] == "NOT_DUE"
        # S4 consults this clock while holding a write transaction. Avoid a nested checkout.
        retry_at = store.read_space("test")["last_formation_at"] + timedelta(hours=1)
        runtime.now = lambda at=retry_at: at
    batches = [
        c.args[2]["episodes"] for c in hub.write.call_args_list if c.args[0] == "episode.formation"
    ]
    assert [len(batch) for batch in batches] == [2] * 16
    runtime.hub = _staging_hub()
    assert runtime.form_space("test")["ran"]
    assert store.staged_count("test") == 0


def test_two_spaces_eighty_messages_publish_five_topics(
    store, project_db, monkeypatch, record_property
):
    from collections import Counter
    from datetime import datetime, timezone

    from memos.project_memory.judge import Answer

    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "0")
    labels = [
        "商户退款对账服务",
        "收银台验收清单",
        "退货回执校验器",
        "跨境结算差异日报",
        "入账异常值班手册",
    ]
    hub = model_hub()

    def judge(scope, state, questions):
        return {k: Answer(k, "no") for k in questions}

    def write(scope, prompt, inputs):
        if scope == "episode.summary" or scope.startswith("episode.extract."):
            rows = inputs["episode"]
            return extract_reply(
                scope,
                {
                    "episode_summary": rows[0]["content"].split("，")[0],
                    "drafts": [
                        {
                            "kind": "decision",
                            "message_id": r["id"],
                            "quote": r["content"],
                            "content": r["content"],
                        }
                        for r in rows
                    ],
                },
            )
        if scope == "dec.status":
            return {
                "actions": [
                    {
                        "id": r["id"],
                        "action": "active",
                        "write_type": "create",
                        "reason": "独立规则",
                    }
                    for r in inputs["new_decisions"]
                ],
                "partial_replacements": [],
            }
        if scope == "episode.formation":
            return {
                "clusters": [
                    {
                        "episode_ids": [
                            r["id"] for r in inputs["episodes"] if name in r["summary"]
                        ],
                        "name": name,
                        "deliverable": name,
                        "independently_deliverable": True,
                        "affects_existing_decisions": False,
                    }
                    for name in labels
                ]
            }
        if scope == "episode.assign":
            return {"attachments": []}
        if scope == "episode.metadata":
            return {
                "summary": "验收规则",
                "description": "当前做法：按批验收。\n\n当前进展：已确定本批验收规则。",
            }
        raise AssertionError(scope)

    hub.judge.side_effect = judge
    hub.write.side_effect = write
    runtime = _runtime(store, project_db, hub)
    with store.transaction() as cur:
        cur.execute("INSERT INTO spaces(id,space_name,project_id) VALUES ('twin','T','project')")
    tasks = {}
    started = time.monotonic()
    for i, space in enumerate(("test", "twin")):
        messages = [
            {
                "message_id": f"{space}-{n}",
                "role": "user",
                "content": f"{labels[n // 16]}，第{n % 16 + 1}项验收必须提交留档记录。",
                "chat_time": (
                    datetime(2026, 12, 17, tzinfo=timezone.utc) + timedelta(seconds=n + i * 8)
                ).isoformat(),
            }
            for n in range(80)
        ]
        result = runtime.accept(
            SimpleNamespace(
                user_id="member",
                project_id="project",
                session_id=f"conversation-{space}",
                space_ids=[space],
                messages=messages,
            )
        )
        tasks[space] = result["task_id"]
        assert result["status"] == "running"
        runtime.acceptance.close_open(space, None)
    runs = _drain(runtime)
    published = set()
    for space, task in tasks.items():
        state = runtime.status(task, "member")
        assert state["status"] == "running", state
        assert not state["memory_views"]["project"]["memory_ids"]
        assert len(store.read_staged(space)) == 10
        formed = runtime.flush(space)
        assert formed["formation"]["ran"], formed
        result = runtime.status(task, "member")
        assert result["status"] == "completed"
        after = result["memory_views"]["project"]
        ids = set(after["memory_ids"])
        assert len(ids) == 5 and not ids.intersection(published)
        published.update(ids)
        rows = project_db.get_topics_detail(None, list(ids))
        assert {r.topic_name for r in rows} == set(labels)
        assert all(r.space_id == space and len(r.decisions) == 16 for r in rows)
    calls = Counter(c.args[0] for c in hub.write.call_args_list + hub.judge.call_args_list)
    record_property("calls", str(dict(calls)))
    record_property("runs", runs)
    record_property("seconds", time.monotonic() - started)
    assert calls["dec.status"] == 20 and runs == 80


def test_formation_expired_planner_cannot_publish_after_takeover(store, project_db):
    from memos.project_memory.formation_run import FormationPlanning

    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub)
    staged = store.read_staged("test")
    other = FormationPlanning(store, "test", staged)
    write = hub.write.side_effect

    def take_over(scope, prompt, inputs):
        if scope == "episode.formation":
            assert other.claim() == "FORMATION_RUNNING"
            with store.transaction() as cur:
                cur.execute(
                    """UPDATE add_jobs SET organize_result=jsonb_set(organize_result,
                       '{formation_planning,until}', '0') WHERE episode_id=%s""",
                    (other.owner,),
                )
            assert other.claim() is None
            assert other.failures == 1
        return write(scope, prompt, inputs)

    hub.write.side_effect = take_over
    result = runtime.flush("test")["formation"]
    assert not result["ran"] and result["reason"] == "FORMATION_CONFLICT"
    assert store.read_topics("test") == []
    assert store.staged_count("test") == 2
    current = store.load_episode(other.owner)["organize_result"]
    assert current["formation_planning"]["token"] == other.token
    other.finish()
    hub.write.side_effect = write
    assert runtime.flush("test")["formation"]["ran"]


def test_formation_expirations_preserve_checkpoint_and_online_receipt(
    store, project_db, monkeypatch
):
    from memos.project_dbs.exceptions import LeaseLostError
    from memos.project_memory import add_runtime
    from memos.project_memory.formation_run import FormationRun

    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub)
    with monkeypatch.context() as m:
        m.setattr(runtime, "_complete_formation", lambda plan, **kw: {"ran": False})
        runtime.flush("test")
    (plan,) = add_runtime.pending_formation_plans(store, "test")
    owner = plan["attachment"]["owner"]

    def receipt():
        with store.transaction(readonly=True) as cur:
            cur.execute(
                """SELECT stage, error, attempt, lease_until, lease_token, topic_ids
                   FROM add_jobs WHERE episode_id=%s""",
                (owner,),
            )
            return cur.fetchone()

    initial = receipt()
    assert initial["stage"] == 5 and initial["lease_token"] is None
    run = FormationRun(store, plan)
    assert run.claim(False)[1] is None
    run.persist({"checked": True})
    for failures in range(1, 4):
        new = FormationRun(store, plan)
        assert new.claim(True)[1] == "FORMATION_RUNNING"
        with store.transaction() as cur:
            cur.execute(
                """UPDATE add_jobs SET organize_result=jsonb_set(organize_result,
                   '{formation_run,until}', '0') WHERE episode_id=%s""",
                (owner,),
            )
        _, reason = new.claim(False)
        assert reason == ("PREPARE_FAILED" if failures == 3 else None)
        assert new.state["failures"] == failures and new.state["records"] == {"checked": True}
        with pytest.raises(LeaseLostError):
            run.persist({"late": True})
        with pytest.raises(LeaseLostError):
            run.release("MODEL_CALL_FAILED")
        assert receipt() == initial
        run = new
    assert runtime.form_space("test")["reason"] == "PREPARE_FAILED"
    assert store.staged_count("test") == 2
    assert runtime.flush("test")["formation"]["ran"]
    assert store.staged_count("test") == 0
    assert [c.args[0] for c in hub.write.call_args_list].count("episode.formation") == 1


def test_reused_message_ids_reach_both_tasks_and_timeline_entries(store, project_db):
    hub = _staging_hub()
    base = hub.write.side_effect

    def write(scope, prompt, inputs):
        if scope == "episode.summary":
            return {"episode_summary": "CSV and PDF exports shipped."}
        if scope.startswith("episode.extract."):
            return extract_reply(
                scope,
                {
                    "drafts": [
                        {
                            "kind": "timeline",
                            "message_id": row["id"],
                            "quote": row["content"],
                            "content": row["content"],
                        }
                        for row in inputs["episode"]
                    ]
                },
            )
        return base(scope, prompt, inputs)

    hub.write.side_effect = write
    hub.judge.side_effect = lambda scope, state, questions: {
        key: Answer(key, "no") for key in questions
    }
    runtime = _runtime(store, project_db, hub, formation_count=1)
    texts = ["CSV export shipped.", "PDF export shipped."]
    tasks = [
        runtime.accept(
            SimpleNamespace(
                user_id="member",
                session_id="exports",
                space_ids=["test"],
                messages=[{"message_id": "same", "role": "user", "content": text}],
            )
        )["task_id"]
        for text in texts
    ]
    (eid,) = runtime.acceptance.close_open("test")
    _drain(runtime)
    assert [runtime.status(task, "member")["status"] for task in tasks] == ["running"] * 2
    assert [d["origin_task_id"] for d in store.load_episode(eid)["drafts"]] == tasks
    runtime.form_due_spaces()
    (topic,) = store.read_topics("test")
    assert [row["content"] for row in topic["timeline"]] == texts
    refs = [row["source_refs"][0] for row in topic["timeline"]]
    assert [(ref["message_id"], ref["message_seq"]) for ref in refs] == [("same", 1), ("same", 2)]
    assert [row["sources"][0]["message_id"] for row in topic["timeline"]] == ["same", "same"]


@pytest.mark.parametrize("size", [49, 50, 51, 52, 100, 101])
def test_background_alternates_fresh_and_retry_without_using_chat_time(store, size):
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO episodes(id,space_id,conversation_key,message_seq_start,
            message_seq_end,first_chat_time,last_chat_time)
            SELECT i::text,'test',i::text,1,1,now(),now()+i*interval '1 day' FROM generate_series(1,%s)i""",
            (size,),
        )
        cur.execute("""INSERT INTO add_jobs(episode_id,space_id,conversation_key,user_id,task_ids,
            stage,accept_time,drafts,organize_result)
            SELECT id,'test',id,'user','{t}',5,now(),'[{}]',jsonb_build_object('staged',
            jsonb_build_object('at',now()+id::int*interval '1 second','attempts',0,
            'awaiting_formation',true)) FROM episodes""")
    seen = set()
    for _ in range(4):
        page = store.read_staged("test", limit=50, background=True)
        ids = [e["id"] for e in page]
        assert len(set(ids)) == min(50, size)
        if not seen:
            assert ids == [str(i) for i in range(1, min(50, size) + 1)]
        else:
            assert len(seen.intersection(ids)) >= 25
        seen.update(ids)
        with store.transaction() as cur:
            cur.execute(
                """UPDATE add_jobs SET organize_result=jsonb_build_object('staged',
                jsonb_build_object('attempts',1,'last_attempt_at',clock_timestamp()))
                WHERE episode_id=ANY(%s)""",
                (ids,),
            )
        if len(seen) == size:
            break
    assert len(seen) == size
    assert store.staged_episode_ids("test")[0] == str(size)


@pytest.mark.parametrize("age", [7 * 86400 - 1, 7 * 86400, 8 * 86400])
def test_flush_preserves_expired_unassigned_drafts_until_background(store, project_db, age):
    runtime = _settled_runtime(store, project_db, _staging_hub(cluster=False), formation_interval=1)
    before = store.read_staged("test")
    later = max(ep["staged_at"] for ep in before) + timedelta(seconds=age)
    runtime.now = lambda: later
    assert runtime.flush("test")["staged_remaining"] == 2
    assert all(ep["drafts"] and ep["staged_attempts"] == 0 for ep in store.read_staged("test"))
    assert runtime.form_space("test")["ran"]
    assert store.staged_count("test") == (2 if age < 7 * 86400 else 0)


def test_expired_final_planning_attempt_does_not_block_next_episode(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime
    from memos.project_memory.formation_run import FormationPlanning

    runtime = _settled_runtime(store, project_db, _staging_hub(), formation_count=1)
    bad, healthy = store.read_staged("test", background=True)
    claim = FormationPlanning(store, "test", [bad])
    for _ in range(3):
        assert claim.claim() is None
        claim.finish("FORMATION_MODEL_UNAVAILABLE")
    assert claim.claim() is None
    with store.transaction() as cur:
        cur.execute(
            """UPDATE add_jobs SET organize_result=jsonb_set(organize_result,
               '{formation_planning,until}', '0') WHERE episode_id=%s""",
            (bad["id"],),
        )
    monkeypatch.setattr(add_runtime, "FORMATION_BATCH_SIZE", 1)
    assert runtime.form_space("test")["deferred"]
    result = runtime.form_space("test")
    assert result["ran"] and set(result["moved"]) == {healthy["id"]}
    assert [e["id"] for e in store.read_staged("test", background=True)] == [bad["id"]]
    assert set(runtime.flush("test")["formation"]["moved"]) == {bad["id"]}


def test_shared_formation_reports_exhaustion_to_each_member(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime
    from tests.project_memory.helpers import task_status

    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub)
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT task_ids FROM add_jobs")
        tasks = [row["task_ids"][0] for row in cur.fetchall()]
    assert len(tasks) == 2

    def interrupted(*args, **kwargs):
        # A storage outage preserves a joint checkpoint even on the last attempt.
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(add_runtime, "commit_formation", interrupted)
        for state in ("running", "running", "failed"):
            assert runtime.form_space("test")["reason"] == "STORE_UNAVAILABLE"
            (topic,) = store.read_topics("test")
            for task in tasks:
                result = task_status(store, project_db, task)
                assert result["memory_views"]["project"]["memory_ids"] == [topic["id"]]
                assert result["status"] == state
    assert runtime.form_space("test", force=True)["ran"]
    assert all(task_status(store, project_db, t)["status"] == "completed" for t in tasks)


def test_unassigned_formation_completes_without_a_topic(store, project_db):
    runtime = _runtime(store, project_db, _staging_hub(cluster=False))
    task = _add(runtime, "alice", "Pool size is 8 connections.", run=False)["task_id"]
    runtime.acceptance.close_open("test")
    _drain(runtime)
    assert runtime.status(task, "alice")["status"] == "running"
    assert runtime.form_space("test")["ran"]
    result = runtime.status(task, "alice")
    assert result["status"] == "completed"
    assert result["memory_views"]["project"]["memory_ids"] == []


def _fail_overview_projection(monkeypatch):
    """Keep testing durable S4 retries even when empty model replies can publish."""
    project = entry_publish._project

    def fail(ctx, changes):
        projected = project(ctx, changes)
        if changes.get("overview_only"):
            projected["warnings"].append("EMBEDDING_UNAVAILABLE")
        return projected

    monkeypatch.setattr(entry_publish, "_project", fail)
    return lambda: monkeypatch.setattr(entry_publish, "_project", project)


def test_partial_topic_ids_do_not_skip_isolated_overview_retries(store, project_db, monkeypatch):
    from tests.project_memory.helpers import task_status

    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub)
    episodes = store.read_staged("test")
    restore = _fail_overview_projection(monkeypatch)
    assert runtime.form_space("test")["reason"] == "MODEL_CALL_FAILED"
    (topic,) = store.read_topics("test")
    with store.transaction() as cur:
        # Force the two isolated jobs into the opposite order from their UUIDs.
        cur.execute("""UPDATE add_jobs SET accept_time=accept_time-interval '1 minute'
                       WHERE episode_id=(SELECT max(episode_id) FROM add_jobs)""")
        cur.execute("UPDATE topics SET extra=extra || jsonb_build_object('committed_at',now())")
    for state in ("running", "failed"):
        assert runtime.form_space("test")["reason"] == "MODEL_CALL_FAILED"
        for ep in episodes:
            job = store.load_episode(ep["id"])
            assert job["receipt_topic_ids"] == [topic["id"]]
            status = task_status(store, project_db, ep["task_ids"][0])
            assert status["status"] == state
            assert status["memory_views"]["project"]["memory_ids"] == [topic["id"]]
    for ep in episodes:
        run = store.load_episode(ep["id"])["organize_result"]["formation_run"]
        assert run["failures"] == 3
    restore()
    assert runtime.form_space("test", force=True)["ran"]
    for ep in episodes:
        assert task_status(store, project_db, ep["task_ids"][0])["status"] == "completed"
    (after,) = store.read_topics("test")
    assert {d["id"] for d in after["decisions"]} == {d["id"] for d in topic["decisions"]}


def test_formation_cannot_release_a_retry_after_its_lease_expires(store, project_db, monkeypatch):
    runtime = _settled_runtime(store, project_db, _staging_hub())

    def interrupt(*args, **kwargs):
        with store.transaction() as cur:
            cur.execute(
                """UPDATE add_jobs SET organize_result=jsonb_set(organize_result,
                   '{formation_run,until}', '0') WHERE organize_result ? 'formation_run'"""
            )
        raise ModelError("provider timed out")

    with monkeypatch.context() as patch:
        patch.setattr(entry_publish, "_finish", interrupt)
        result = runtime.form_space("test")
        assert not result["ran"] and result["reason"] == "FORMATION_CONFLICT"
    assert runtime.form_space("test")["ran"]


def test_unassigned_formation_rechecks_ownership_and_time_before_commit(
    store, project_db, monkeypatch
):
    from memos.project_memory import add_runtime

    runtime = _settled_runtime(store, project_db, _staging_hub(cluster=False))
    version = store.read_space("test")["formation_version"]
    commit = add_runtime.commit_formation

    def delayed_commit(store, changes):
        with store.transaction() as cur:
            cur.execute(
                """UPDATE add_jobs SET organize_result=jsonb_set(organize_result,%s,'0')
                   WHERE organize_result ? %s""",
                (["formation_planning", "until"], "formation_planning"),
            )
        return commit(store, changes)

    with monkeypatch.context() as patch:
        patch.setattr(add_runtime, "commit_formation", delayed_commit)
        result = runtime.flush("test")["formation"]
    assert not result["ran"] and result["reason"] == "FORMATION_CONFLICT"
    assert store.read_space("test")["formation_version"] == version
    assert runtime.flush("test")["formation"]["ran"]


@pytest.mark.parametrize("isolated", [True, False])
def test_formation_isolation_and_late_page_failure_have_distinct_status(isolated):
    from memos.project_memory.add_runtime import _formation_result

    done = {
        "ran": True,
        "formation_version": 2,
        "staged": 1,
        "topic_ids": ["a"],
        "created_topic_ids": ["a"],
        "moved": {"e": "a"},
        "rejected": [],
    }
    failed = {"ran": False, "reason": "MODEL_CALL_FAILED"}
    outcome = _formation_result([done, failed], isolated=isolated)
    assert outcome["ran"] is isolated and outcome["moved"] == {"e": "a"}
    assert outcome.get("reason") == (None if isolated else "MODEL_CALL_FAILED")


@pytest.mark.parametrize("failure", ["model", "witness"])
def test_formation_retries_one_batch_under_space_lock_then_rotates(
    store, project_db, monkeypatch, failure
):
    from memos.project_memory import add_runtime
    from tests.project_memory.helpers import task_status

    hub = _staging_hub()
    runtime = _settled_runtime(store, project_db, hub, formation_count=1)
    peer = _runtime(store, project_db, _staging_hub(), formation_count=1)
    monkeypatch.setattr(add_runtime, "FORMATION_BATCH_SIZE", 2)
    for i in range(3):
        _add(runtime, f"next-{i}", f"Connection limit {i + 1}.", run=False)
    runtime.acceptance.close_open("test")
    _drain(runtime)
    queue = store.read_staged("test", background=True)
    ids = [ep["id"] for ep in queue]
    calls = []
    write = hub.write.side_effect

    def unavailable(scope, prompt, inputs):
        if scope == "episode.formation":
            calls.append([e["id"] for e in inputs["episodes"]])
            assert peer.flush("test")["formation"]["reason"] == "FORMATION_RUNNING"
            assert all(e["staged_attempts"] == 0 for e in store.read_staged("test"))
            if failure == "model":
                raise ModelError("bad batch")
        return write(scope, prompt, inputs)

    hub.write.side_effect = unavailable
    with monkeypatch.context() as patch:
        if failure == "witness":
            patch.setattr(
                add_runtime.FormationPlanning,
                "attach",
                Mock(side_effect=add_runtime.DraftWitnessError("missing evidence")),
            )
        result = runtime.form_space("test")
    assert not result["ran"]
    assert calls == [ids[:2]] * 4
    assert store.read_topics("test") == []
    after = store.read_staged("test", background=True)
    assert [e["id"] for e in after[:3]] == ids[2:]
    assert {e["id"] for e in after[3:]} == set(ids[:2])
    assert [e["staged_attempts"] for e in after] == [0, 0, 0, 1, 1]
    for ep in after[3:]:
        assert "formation_planning" not in ep["organize_result"]
        assert ep["drafts"]
        assert task_status(store, project_db, ep["task_ids"][0])["status"] == "running"
    assert set(peer.form_space("test")["moved"]) == set(ids[2:4])


def test_formation_retry_success_does_not_charge_internal_failures(store, project_db):
    hub = _staging_hub(cluster=False)
    runtime = _settled_runtime(store, project_db, hub)
    write = hub.write.side_effect
    calls = []

    def temporary(scope, prompt, inputs):
        if scope == "episode.formation":
            calls.append([ep["id"] for ep in inputs["episodes"]])
            if len(calls) <= 3:
                return {}
        return write(scope, prompt, inputs)

    hub.write.side_effect = temporary
    assert runtime.form_space("test")["ran"]
    assert calls == [calls[0]] * 4
    assert [e["staged_attempts"] for e in store.read_staged("test")] == [1, 1]


def test_flush_rotates_exhausted_page_before_next_flush(store, project_db, monkeypatch):
    from memos.project_memory import add_runtime

    monkeypatch.setattr(add_runtime, "FORMATION_BATCH_SIZE", 2)
    hub = _staging_hub(formation_error=True)
    runtime = _settled_runtime(store, project_db, hub)
    for i in range(2):
        _add(runtime, f"other-{i}", f"Worker pool size {i}.", run=False)
    runtime.acceptance.close_open("test")
    _drain(runtime)
    original = store.staged_episode_ids("test")
    first = set(original[:2])
    assert runtime.flush("test")["formation"]["deferred"]
    queue = store.staged_episode_ids("test")
    assert set(queue[-2:]) == first
    runtime.hub = _staging_hub()
    assert runtime.flush("test")["staged_remaining"] == 0
    batches = [
        {e["id"] for e in call.args[2]["episodes"]}
        for call in runtime.hub.write.call_args_list
        if call.args[0] == "episode.formation"
    ]
    assert batches == [set(original[2:]), first]
