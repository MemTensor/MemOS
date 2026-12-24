"""S4 contention with independent clients. Observe real PostgreSQL lock waits and rollbacks."""

import multiprocessing
import os
import time

from concurrent.futures import ProcessPoolExecutor
from dataclasses import replace
from datetime import timedelta
from unittest.mock import patch

import pytest

from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddStage
from memos.project_memory import entry_publish
from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_queue import Worker
from memos.project_memory.add_queue.steps import EntryStep, StepContext
from memos.project_memory.add_store import PostgresAddStore, json_value
from memos.project_memory.entry_hot import acquire, queues
from tests.project_memory import test_add_entries as entries
from tests.project_memory.helpers import drain, project_db_on
from tests.project_memory.test_experience_batches import Hub, action


add_store = entries.add_store
space = entries.space
LEASE = timedelta(minutes=5)
STAGE = AddStage.ORGANIZE_ENTRIES


def _pair(store, db, kind):
    """Prepare two confirmations of one shared row from distinct conversations."""
    text = (
        "Pool size is 8 connections." if kind == "decision" else "Raised the pool after timeouts."
    )
    hub = entries._lane_hub()
    ctx, _, _ = entries._two_attached(store, db, hub, text, text)
    if kind == "experience":
        # The first Experience becomes the candidate. Two later Episodes confirm it.
        Worker(db, EntryStep(db, ctx), 1, LEASE).run_job(db.claim_job(STAGE, LEASE))
        entries._add(AddAcceptance(store, db=db), "t3", text, conversation="c")
        drain(db, entries._all_steps(db, store, hub)[:3])
        ctx = replace(ctx, hub=Hub(lambda ids: [action(ids[0])]))
    jobs = [db.claim_job(STAGE, LEASE) for _ in range(2)]
    assert jobs[0].conversation_key != jobs[1].conversation_key
    return ctx, jobs


def _prepare(ctx, job, kind):
    plan = ctx.store.load_episode(job.episode_id)["topic_plan"]
    selected = {d["draft_id"] for d in entry_publish._drafts(plan) if d["kind"] == kind}
    assert len(selected) == 1
    changes = entry_publish._prepare(ctx, plan, kind, selected)
    assert set(changes["draft_entries"]) == selected
    return changes


def _publish(schema, job, changes, pipe):
    """Run the production publisher. Rendezvous once before the lock, once after the DML."""
    db = project_db_on(os.environ["PG_TEST_DSN"], schema)
    try:
        store = PostgresAddStore({"schema_name": schema, "embedding_dimension": 3}, pool=db.pool)
        read, write = entry_publish.read_space, entry_publish._write_topics

        def before(cursor, *args, **kwargs):
            cursor.execute("SELECT pg_backend_pid() AS pid")
            pipe.send(cursor.fetchone()["pid"])
            assert pipe.poll(30) and pipe.recv() == "start"
            return read(cursor, *args, **kwargs)

        def after(*args, **kwargs):
            result = write(*args, **kwargs)
            pipe.send("written")
            assert pipe.poll(30) and pipe.recv() == "commit"
            return result

        with (
            patch.object(entry_publish, "read_space", before),
            patch.object(entry_publish, "_write_topics", after),
        ):
            return entry_publish._publish(StepContext(store, None), changes, job, None)
    finally:
        db.close()
        pipe.close()


def _blocked(store, waiter, holder):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        with store.transaction(readonly=True) as cur:
            cur.execute("SELECT pg_blocking_pids(%s) AS pids", (waiter,))
            if holder in cur.fetchone()["pids"]:
                return True
        time.sleep(0.02)
    return False


def _row(store, kind):
    (topic,) = store.read_topics("s")
    (row,) = topic[kind + "s"]
    return row


@pytest.mark.parametrize("kind", ["decision", "experience"])
def test_s4_transactions_serialize_and_reject_a_stale_snapshot(
    add_store, project_db, space, kind, record_property
):
    ctx, jobs = _pair(add_store, project_db, kind)
    seed = _row(add_store, kind)
    changes = [_prepare(ctx, job, kind) for job in jobs]
    spawn = multiprocessing.get_context("spawn")
    left, remote_left = spawn.Pipe()
    right, remote_right = spawn.Pipe()
    with left, right, remote_left, remote_right, ProcessPoolExecutor(2, mp_context=spawn) as pool:
        a, b = [
            pool.submit(_publish, add_store.schema_name, job, change, pipe)
            for job, change, pipe in zip(jobs, changes, (remote_left, remote_right), strict=True)
        ]
        assert left.poll(30) and right.poll(30)
        first, second = left.recv(), right.recv()
        assert first != second
        left.send("start")
        assert left.poll(10) and left.recv() == "written"
        right.send("start")
        try:
            assert _blocked(add_store, second, first)
            record_property("pg_blocking_pids", f"{second} waits for {first}")
            assert not right.poll()
            assert _row(add_store, kind)["row_version"] == seed["row_version"]
        finally:
            left.send("commit")
            right.send("commit")
        assert a.result(timeout=10) == []
        assert right.poll(10) and right.recv() == "written"
        (failure,) = b.result(timeout=10)
        assert failure["reason"] == "version_conflict" and failure["roots"] == [seed["id"]]
    assert _row(add_store, kind)["row_version"] == seed["row_version"] + 1
    refreshed = _prepare(ctx, jobs[1], kind)
    assert entry_publish._publish(ctx, refreshed, jobs[1], None) == []
    row = _row(add_store, kind)
    assert row["row_version"] == seed["row_version"] + 2
    assert len(row["sources"]) == len(seed["sources"]) + 2


def _take(store, job, key):
    return acquire(
        store, job.space_id, job.episode_id, job.lease_token, [key], plan={}, deferred=[]
    )


def _remote_take(schema, job, key):
    db = project_db_on(os.environ["PG_TEST_DSN"], schema)
    try:
        store = PostgresAddStore({"schema_name": schema, "embedding_dimension": 3}, pool=db.pool)
        return _take(store, job, key)
    finally:
        queues.release(job.space_id, job.lease_token)
        db.close()


@pytest.mark.parametrize("kind", ["decision", "experience"])
def test_hot_wait_order_survives_process_and_lease_changes(add_store, project_db, space, kind):
    ctx, jobs = _pair(add_store, project_db, kind)
    first, second = sorted(jobs, key=lambda job: (job.accept_time, job.episode_id))
    snapshot = _row(add_store, kind)
    key = f"{kind}:{snapshot['id']}"
    changes = _prepare(ctx, first, kind)
    entries._add(
        AddAcceptance(add_store, db=project_db), "other", "Unrelated work.", conversation="d"
    )
    drain(project_db, entries._all_steps(project_db, add_store, entries._lane_hub())[:3])
    unrelated = project_db.claim_job(STAGE, LEASE)
    with add_store.transaction() as cur:
        for job in [first, second, unrelated]:
            target = key if job is not unrelated else kind + ":other"
            cur.execute(
                "UPDATE add_jobs SET organize_result=organize_result || %s WHERE episode_id=%s",
                (json_value({"s4_hot": {"keys": [target]}}), job.episode_id),
            )

    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:

        def allowed(job, target):
            return pool.submit(_remote_take, add_store.schema_name, job, target).result(timeout=30)

        # A later claimant arrives first. Both queue order and ownership are database-visible.
        assert not allowed(second, key)
        assert _take(add_store, first, key)
        try:
            assert not allowed(second, key)
            assert allowed(unrelated, kind + ":other")
            with add_store.transaction() as cur:
                cur.execute(
                    "UPDATE add_jobs SET lease_until=clock_timestamp() - interval '1 second' WHERE episode_id=%s",
                    (first.episode_id,),
                )
            owner = project_db.claim_job(STAGE, LEASE)
            assert owner.episode_id == first.episode_id and owner.lease_token != first.lease_token
            assert _take(add_store, owner, key)
        finally:
            queues.release(space, first.lease_token)
        try:
            assert queues.held(space, owner.lease_token) == [key]
            with pytest.raises(LeaseLostError):
                _take(add_store, first, key)
            with pytest.raises(LeaseLostError):
                entry_publish._publish(ctx, changes, first, None)
            assert _row(add_store, kind) == snapshot
            assert not allowed(second, key)
            fresh = _prepare(ctx, owner, kind)
            assert entry_publish._publish(ctx, fresh, owner, None) == []
            project_db.advance_job(None, owner, AddStage.DONE)
        finally:
            queues.release(space, owner.lease_token)
        assert allowed(second, key)
        assert add_store.load_episode(second.episode_id)["attempt"] == 0
