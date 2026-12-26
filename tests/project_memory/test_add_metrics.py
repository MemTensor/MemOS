"""Per-Add timing and token attribution from the Episode event log."""

import json
import os

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest

from memos.llms.usage import CHAT, record_usage
from memos.project_memory.add_metrics import allocate, attribute, episode_timeline, task_metrics
from memos.project_memory.add_queue import QueueSettings
from memos.project_memory.add_runtime import EpisodeAddRuntime, RuntimeSettings
from memos.project_memory.judge import Answer, ModelError
from tests.project_memory.helpers import add_store_on, drain, model_hub, task_status


T0 = datetime(2026, 11, 23, 8, 0, tzinfo=timezone.utc)


def _row(**counts):
    return {"kind": CHAT, "model": "m", **dict.fromkeys(_COUNTERS, 0), **counts}


_COUNTERS = (
    "calls",
    "failed_calls",
    "calls_without_usage",
    "prompt_tokens",
    "completion_tokens",
    "total_tokens",
    "cached_tokens",
    "reasoning_tokens",
)


def test_allocate_is_exact_and_deterministic():
    assert allocate(101, {"a": 300, "b": 100}) == {"a": 76, "b": 25}
    assert allocate(1, {"b": 1, "a": 1}) == {"a": 1, "b": 0}
    assert allocate(0, {"a": 1}) == {"a": 0}
    for total in range(50):
        assert sum(allocate(total, {"a": 7, "b": 5, "c": 1}).values()) == total


def test_attribute_splits_tokens_without_loss_and_keeps_calls_whole():
    rows = [_row(calls=3, prompt_tokens=1000, completion_tokens=7, total_tokens=1007)]
    shares = attribute(rows, {"t1": 2, "t2": 1})
    for name in ("prompt_tokens", "completion_tokens", "total_tokens"):
        assert shares["t1"][0][name] + shares["t2"][0][name] == rows[0][name]
    assert shares["t1"][0]["prompt_tokens"] == 667
    assert shares["t1"][0]["calls"] == shares["t2"][0]["calls"] == 3


def test_timeline_separates_queue_run_and_retry_wait():
    def event(kind, seconds, **detail):
        return {
            "event": kind,
            "at": T0 + timedelta(seconds=seconds),
            "stage": "extracting",
            "attempt": 0,
            "detail": detail,
        }

    timeline = episode_timeline(
        {"id": "e", "outcome": "skipped"},
        [
            event("opened", 0),
            event("closed", 5),
            event("published", 5),
            event("claimed", 6, label="p", token="a"),
            event("stage_done", 6.5, token="a", run_ms=500, next_stage="retry_wait", applied=True),
            event("published", 9),
            event("published", 30),  # A stale redelivery does not restart the queue clock.
            event("claimed", 10, label="p", token="b"),
            event(
                "stage_done", 11, token="b", run_ms=1000, next_stage="done", usage=[_row(calls=1)]
            ),
            event("finished", 11, outcome="skipped"),
        ],
    )
    assert timeline["buffer_ms"] == 5000
    assert timeline["processing_ms"] == 6000
    assert timeline["queue_ms"] == 2000
    assert timeline["run_ms"] == 1500
    assert timeline["retry_wait_ms"] == 2500
    assert timeline["other_ms"] == 0
    assert (timeline["claims"], timeline["retries"], timeline["publishes"]) == (2, 1, 3)
    assert timeline["usage"][0]["calls"] == 1


@pytest.fixture
def store():
    dsn = os.getenv("PG_TEST_DSN")
    if not dsn:
        pytest.skip("PG_TEST_DSN is required")
    db = add_store_on(
        {"dsn": dsn, "schema_name": f"add_metrics_{uuid4().hex}", "embedding_dimension": 3},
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


def _runtime(store, project_db, hub, **kwargs):
    return EpisodeAddRuntime(
        store, hub, project_db, RuntimeSettings(), queue_settings=QueueSettings(worker=False),
        **kwargs,
    )  # fmt: skip


def test_merged_episode_bills_each_add_by_its_turns(store, project_db, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_EPISODE_MAX_TURNS", "2")
    calls = []

    def write(scope, _prompt, _inputs):
        calls.append(scope)
        if scope == "episode.extract.timeline" and calls.count(scope) == 1:
            record_usage(CHAT, "chat-m", {"prompt_tokens": 500})
            raise ModelError("provider timeout")
        record_usage(CHAT, "chat-m", {"prompt_tokens": 1000, "completion_tokens": 101})
        return {"episode_summary": "", "drafts": []}

    hub = model_hub()
    hub.write.side_effect = write
    # Two requests, two Turns: S1 asks one switch question, answered "no switch".
    hub.judge.side_effect = lambda scope, state, questions: {q: Answer(q, "no") for q in questions}
    runtime = _runtime(store, project_db, hub)

    def add(task_id, text):
        return runtime.accept(
            SimpleNamespace(
                task_id=task_id,
                user_id="member",
                session_id="conversation",
                space_ids=["test"],
                messages=[
                    {"message_id": f"{task_id}:user", "role": "user", "content": text},
                    {"role": "assistant", "content": "OK"},
                ],
            )
        )

    def metrics(task_id):
        with store.transaction(readonly=True) as cursor:
            return task_metrics(cursor, "project", task_id, "member")

    add("task-a", "a" * 298)  # 300 characters including the reply.
    open_metrics = metrics("task-a")
    assert open_metrics["completed_at"] is None and open_metrics["closed_at"] is None
    assert open_metrics["episodes"][0]["state"] == "open"

    add("task-b", "b" * 98)  # The second Turn closes the Episode.
    # S1, then S2 fails once and its retry ends the Episode skipped. Extraction asks one call
    # per entry type plus the summary, and retries only the failed Timeline call.
    assert drain(project_db, runtime.steps) == 3
    assert len(calls) == 5
    assert calls[-1] == "episode.extract.timeline"

    first, second = metrics("task-a"), metrics("task-b")
    (episode,) = first["episodes"]
    assert episode["outcome"] == "skipped" and episode["close_reason"] == "turn_count"
    assert (episode["claims"], episode["retries"], episode["turns"], episode["tasks"]) == (
        3,
        1,
        2,
        2,
    )
    assert [stage["label"] for stage in episode["stages"]] == ["segment", "extract", "extract"]
    assert [stage["next_stage"] for stage in episode["stages"]] == [
        "extract",
        "retry_wait",
        "done",
    ]
    assert episode["stages"][1]["error"] == "ModelError"
    assert episode["unfinished_stages"] == 0
    assert episode["usage"][0]["prompt_tokens"] == 4500
    assert episode["processing_ms"] is not None and episode["buffer_ms"] is not None

    assert first["latency_ms"] >= second["latency_ms"] >= 0
    assert first["completed_at"] == second["completed_at"]
    a, b = first["usage"]["models"][0], second["usage"]["models"][0]
    assert (a["prompt_tokens"], b["prompt_tokens"]) == (3375, 1125)
    assert (a["completion_tokens"], b["completion_tokens"]) == (303, 101)
    assert a["total_tokens"] + b["total_tokens"] == 4904
    assert first["usage"]["complete"] and second["usage"]["complete"]
    assert first["usage"]["attribution"] == "turn_characters"
    json.dumps(metrics("task-a"))  # metrics stay JSON-serializable


def test_usage_without_provider_counts_is_not_complete(store, project_db):
    hub = model_hub()

    def write(scope, _prompt, _inputs):
        record_usage(CHAT, "local-model", None)
        return {"episode_summary": "", "drafts": []}

    hub.write.side_effect = write
    runtime = _runtime(store, project_db, hub)
    task = runtime.accept(
        SimpleNamespace(
            user_id="member",
            space_ids=["test"],
            messages=[{"role": "user", "content": "We decided to keep weekly reviews."}],
        )
    )["task_id"]
    drain(project_db, runtime.steps)
    metrics = runtime.status(task, "member")["memory_views"]["project"]["metrics"]
    assert metrics["completed_at"] is not None
    assert metrics["usage"]["models"][0]["calls_without_usage"] == 4
    assert metrics["usage"]["complete"] is False


def test_a_job_without_task_owners_keeps_status_readable(store, project_db):
    """A row whose hand-off lost task_owners has no accepted_at; metrics must not crash."""
    with store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO episodes (id, space_id, conversation_key, message_seq_start,
                                     message_seq_end, first_chat_time, last_chat_time)
               VALUES ('no-owner', 'test', 'chat', 1, 1, now(), now())"""
        )
        cursor.execute(
            """INSERT INTO add_jobs (episode_id, space_id, conversation_key, user_id, task_ids,
                                     stage, accept_time)
               VALUES ('no-owner', 'test', 'chat', 'member', ARRAY['task-x'], 5, now())"""
        )
    with store.transaction(readonly=True) as cursor:
        metrics = task_metrics(cursor, "project", "task-x", None)
    assert metrics["accepted_at"] is None
    assert metrics["episodes"][0]["outcome"] == "skipped"
    json.dumps(metrics)


def _event(kind, seconds, **detail):
    return {
        "event": kind,
        "at": T0 + timedelta(seconds=seconds),
        "stage": "organizing",
        "attempt": 1,
        "detail": detail,
    }


def test_stage_end_pairs_with_its_claim_by_lease_token():
    # Stage N+1 is claimed before stage N's worker records its end.
    timeline = episode_timeline(
        {"id": "e", "outcome": "pending"},
        [
            _event("published", 0),
            _event("claimed", 1, label="space", token="n"),
            _event("published", 3),
            _event("claimed", 3.5, label="merge", token="n1"),
            _event("stage_done", 4, token="n", run_ms=3000, next_stage="awaiting_merge"),
            _event("stage_done", 6, token="n1", run_ms=2500, next_stage="committing"),
        ],
    )
    assert [stage["label"] for stage in timeline["stages"]] == ["space", "merge"]
    assert [stage["run_ms"] for stage in timeline["stages"]] == [3000, 2500]
    assert timeline["unfinished_stages"] == 0


def test_a_retry_that_did_not_apply_is_not_counted():
    timeline = episode_timeline(
        {"id": "e", "outcome": "pending"},
        [
            _event("claimed", 0, token="old"),
            _event("claimed", 5, token="new"),
            _event("stage_done", 6, token="old", next_stage="retry_wait", applied=False),
            _event("published", 9),
        ],
    )
    assert (timeline["retries"], timeline["retry_wait_ms"]) == (0, 0)


def test_episode_finished_before_event_recording_uses_its_update_time():
    timeline = episode_timeline(
        {
            "id": "e",
            "outcome": "committed",
            "opened_at": T0,
            "closed_at": T0 + timedelta(seconds=1),
            "updated_at": T0 + timedelta(seconds=9),
        },
        [],
    )
    assert timeline["finished_estimated"] is True
    assert timeline["processing_ms"] == 8000


def test_space_clear_removes_the_adds_it_cleared(store, project_db):
    runtime = _runtime(store, project_db, Mock())
    task = runtime.accept(
        SimpleNamespace(
            user_id="member",
            session_id="conversation",
            space_ids=["test"],
            messages=[{"role": "user", "content": "We decided to keep weekly reviews."}],
        )
    )["task_id"]
    assert task_status(store, project_db, task) is not None
    project_db.clear_space("test")
    # The Episode, its job and its events are deleted with the space's memory.
    assert task_status(store, project_db, task) is None
    with store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT count(*) AS n FROM add_jobs")
        assert cursor.fetchone()["n"] == 0


def test_embedding_backends_without_usage_make_the_bill_incomplete(store, project_db):
    from memos.llms.usage import meter_usage

    runtime = _runtime(
        store,
        project_db,
        Mock(),
        embedder=lambda texts: [[0.0, 0.0, 1.0] for _ in texts],
        embedding_model_id="local-embed",
    )
    with meter_usage() as meter:
        runtime.embedder(["text"])
    assert meter.summary()[0]["model"] == "local-embed"
    assert meter.summary()[0]["calls_without_usage"] == 1


def test_late_metadata_cost_counts_without_extending_entry_latency():
    timeline = episode_timeline(
        {"id": "e", "closed_at": T0},
        [
            _event("claimed", 0, label="merge", token="m"),
            _event("stage_done", 1, token="m", run_ms=1000, usage=[_row(calls=1, total_tokens=7)]),
            _event("finished", 1, outcome="committed"),
            _event("metadata_done", 4, run_ms=3000, usage=[_row(calls=1, total_tokens=20)]),
        ],
    )

    assert timeline["usage"][0]["total_tokens"] == 27
    assert timeline["usage"][0]["calls"] == 2
    assert timeline["metadata_run_ms"] == 3000
    assert timeline["processing_ms"] == timeline["run_ms"] == 1000
    assert timeline["unfinished_stages"] == 0


def test_replay_reopens_the_failed_timeline_until_the_new_run_finishes():
    events = [_event("finished", 1, outcome="failed"), _event("replayed", 2)]
    pending = episode_timeline({"id": "e", "outcome": "pending"}, events)
    assert pending["finished_at"] is None and pending["outcome"] == "pending"
    events.append(_event("finished", 3, outcome="staged"))
    assert episode_timeline({"id": "e", "outcome": "staged"}, events)["outcome"] == "staged"


def test_shared_turn_counts_once_and_bills_each_tasks_own_fragments(store):
    events = [
        _event("turn", 1, turn_id="turn:1", task_id="ask", chars=2),
        _event("turn", 2, turn_id="turn:1", task_id="work", chars=3),
        _event("turn", 3, turn_id="turn:1", task_id="work", chars=5),
    ]
    with store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO episodes (id, space_id, conversation_key, message_seq_start,
                                     message_seq_end, first_chat_time, last_chat_time)
               VALUES ('shared', 'test', 'chat', 1, 3, now(), now())"""
        )
        cursor.execute(
            """INSERT INTO add_jobs (episode_id, space_id, conversation_key, user_id, task_ids,
                                     stage, accept_time, stage_events)
               VALUES ('shared', 'test', 'chat', 'member', ARRAY['ask', 'work'], 5, now(), %s)""",
            (json.dumps(events, default=str),),
        )
        for task, share in (("ask", 0.2), ("work", 0.8)):
            (episode,) = task_metrics(cursor, "project", task, None)["episodes"]
            assert (episode["turns"], episode["task_turns"], episode["tasks"]) == (1, 1, 2)
            assert episode["share"] == share
