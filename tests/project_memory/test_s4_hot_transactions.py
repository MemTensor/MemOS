"""S4 contention with independent clients. Observe real PostgreSQL lock waits and rollbacks."""

import multiprocessing
import os
import time

from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from queue import Queue
from unittest.mock import patch

import pytest

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddStage
from memos.project_memory import entry_hot, entry_publish
from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_queue import Worker
from memos.project_memory.add_queue.steps import EntryStep, StepContext
from memos.project_memory.add_store import PostgresAddStore, json_value, read_space
from memos.project_memory.entry_hot import acquire, queues
from memos.project_memory.formation_run import FormationRun
from tests.project_memory import test_add_entries as entries
from tests.project_memory import test_decision_status as decisions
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


def _register(store, eid, keys, **fields):
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET organize_result=organize_result || %s WHERE episode_id=%s",
            (json_value({"s4_hot": {"keys": keys, **fields}}), eid),
        )
        assert cur.rowcount == 1


@pytest.mark.parametrize("formation_first", [True, False])
def test_formation_and_s4_share_the_hot_queue_but_not_across_spaces(
    add_store, project_db, space, formation_first
):
    key = "decision:pool"
    other = project_db.create_space("p", "Other").id
    order = ["detached", "normal"] if formation_first else ["normal", "detached"]
    for eid in order:
        decisions.stage(add_store, space, eid, 2, "pool")
        _register(add_store, eid, [key])
    plan = {
        "space_id": space,
        "attachment": {"owner": "detached", "key": "assigned"},
        "assignments": [{"episodes": [{"id": "detached"}]}],
    }
    with add_store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET stage=5,organize_result=organize_result || %s WHERE episode_id='detached'",
            (json_value({"formation_plan": plan}),),
        )
    run = FormationRun(add_store, plan)
    assert run.claim(False) == (plan, None)
    job = project_db.claim_job(STAGE, LEASE)
    assert job.episode_id == "normal"
    decisions.stage(add_store, other, "separate", 3, "pool")
    _register(add_store, "separate", [key])
    isolated = project_db.claim_job(STAGE, LEASE)
    assert isolated.space_id == other
    # Observe the coordinator waiting on the Space lock before it can elect a holder.
    pids = Queue()

    def observe(cur, *args, **kwargs):
        cur.execute("SELECT pg_backend_pid() AS pid")
        pids.put(cur.fetchone()["pid"])
        return read_space(cur, *args, **kwargs)

    def forming():
        return acquire(add_store, space, run.owner, run.token, run.hot, plan=plan, deferred=[])

    def normal():
        return _take(add_store, job, key)

    head, next_in_line = (forming, normal) if formation_first else (normal, forming)
    try:
        with ThreadPoolExecutor(2) as pool:
            with add_store.transaction() as cur:
                read_space(cur, space, lock=True)
                cur.execute("SELECT pg_backend_pid() AS pid")
                holder = cur.fetchone()["pid"]
                with patch.object(entry_hot, "read_space", observe):
                    future = pool.submit(head)
                    assert _blocked(add_store, pids.get(timeout=5), holder)
                # A different Space with the very same key must make progress now.
                assert pool.submit(_take, add_store, isolated, key).result(timeout=5)
            assert future.result(timeout=5)
        assert not next_in_line()
        if formation_first:
            with add_store.transaction() as cur:
                run._check(cur)
                cur.execute(sql.FORMATION_RECEIPT, (json_value({}), run.owner))
            queues.release(space, run.token)
        else:
            project_db.advance_job(None, job, AddStage.DONE)
            queues.release(space, job.lease_token)
        assert next_in_line()
    finally:
        queues.release(space, job.lease_token)
        queues.release(space, run.token)
        queues.release(other, isolated.lease_token)


def test_twice_superseded_key_fences_current_parent_and_defers_only_linked_groups(
    add_store, project_db, space, monkeypatch
):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "0")

    def replace_rule(old, new):
        return [decisions.change(new, "active"), decisions.change(old[0]["id"], "archived", new)]

    versions = []
    for day in (1, 2, 3):
        plan = decisions.stage(add_store, space, f"version-{day}", day, f"pool size {day}")
        changes = decisions.prepare(add_store, plan, decisions.active if day == 1 else replace_rule)
        decisions.commit(add_store, changes)
        versions.extend(changes["decision_batch"]["rows"])
    assert len(set(versions)) == 3
    for eid in ("old-waiter", "new-waiter"):
        decisions.stage(add_store, space, eid, 4, "pool")
    original, middle, live = [f"decision:{i}" for i in versions]
    _register(add_store, "old-waiter", [original])
    changes = {
        "draft_entries": {
            k: {"kind": "decision", "entries": [k]} for k in ("first", "second", "sibling", "free")
        }
    }
    failures = [
        {
            "entry_type": "decision",
            "entry_ids": [did],
            "roots": roots,
            "reason": "version_conflict",
        }
        for did, roots in [
            ("first", [versions[1], "shared"]),
            ("second", [versions[2]]),
            ("sibling", ["shared"]),
            ("free", ["free"]),
        ]
    ]
    hot = entry_hot.registration(changes, failures, 0)
    _register(add_store, "new-waiter", **hot)
    first, second = (project_db.claim_job(STAGE, LEASE) for _ in range(2))
    assert _take(add_store, first, original)
    try:
        assert queues.held(space, first.lease_token) == [live]
        deferred = []
        drafts = [{"draft_id": k} for k in changes["draft_entries"]]
        plan = {"staging_episode": {"drafts": drafts}}
        assert acquire(
            add_store,
            space,
            second.episode_id,
            second.lease_token,
            hot["keys"],
            plan=plan,
            deferred=deferred,
        )
        assert queues.held(space, second.lease_token) == ["decision:free"]
        assert [d.get("committed", False) for d in drafts] == [True, True, True, False]
        assert {g["failure"]["entry_ids"][0] for g in deferred} == {"first", "second", "sibling"}
        with add_store.transaction() as cur:
            busy = entry_hot.reserved(cur, space, second.episode_id, [])
        assert busy == {original, middle, live}
    finally:
        queues.release(space, first.lease_token)
        queues.release(space, second.lease_token)
