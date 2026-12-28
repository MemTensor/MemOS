"""Hold a queue election open and inspect a second PostgreSQL connection."""

from contextlib import contextmanager, nullcontext
from types import SimpleNamespace

import pytest

from memos.project_memory.entry_hot import acquire
from tests.project_memory import test_committed_retrieval as db
from tests.project_memory.test_s4_claim import _put


setup = db.setup


@contextmanager
def _claim_store(store):
    """Delay commit after selecting the holder; bound waits on competing connections."""
    with store.transaction() as cur:
        cur.execute("SET LOCAL lock_timeout='300ms'")
        yield SimpleNamespace(transaction=lambda: nullcontext(cur))


def _lease(store):
    with store.transaction() as cur:
        cur.execute("""UPDATE add_jobs SET lease_token=episode_id,
                       lease_until=clock_timestamp()+interval '2 minutes'""")


def test_hot_claim_only_blocks_the_same_logical_entry(setup):
    from psycopg2.errors import LockNotAvailable

    store, _, _, _, space, _ = setup
    for i, (eid, key) in enumerate([("first", "a"), ("peer", "b"), ("tail", "a")]):
        _put(store, space, eid, [key], i + 1)
    _lease(store)
    with _claim_store(store) as first:
        # Resolve durable targets again even if the caller has an old key.
        assert acquire(first, space, "first", "first", ["experience:old"])
        with _claim_store(store) as peer:
            assert acquire(peer, space, "peer", "peer", ["experience:b"])
        with pytest.raises(LockNotAvailable), _claim_store(store) as tail:
            acquire(tail, space, "tail", "tail", ["experience:a"])
    assert not acquire(store, space, "tail", "tail", ["experience:a"])


def test_s4_and_formation_coordination_only_locks_pending_overviews(setup):
    from psycopg2.errors import LockNotAvailable

    from memos.project_memory.add_store import json_value
    from memos.project_memory.entry_publish import OVERVIEW_FIELDS, _claim_overviews
    from tests.project_memory.test_decision_status import stage

    store, _, _, _, space, _ = setup
    with store.transaction() as cur:
        for tid in ["x", "y"]:
            cur.execute(
                """INSERT INTO topics(id, space_id, topic_name, topic_summary, topic_description,
                   first_chat_time, last_chat_time) VALUES (%s,%s,%s,'','',now(),now())""",
                (tid, space, tid),
            )
    plans = {}
    for i, (eid, tid) in enumerate([("first", "x"), ("peer", "y"), ("batch", "x")]):
        stage(store, space, eid, 1, "edit")
        plan = plans[eid] = {
            "space_id": space,
            "attachment": {"owner": eid},
            "s4_started_at": i + 1,
            "assignments": [{"topic": {"id": tid}}],
        }
        if eid == "peer":
            plan["assignments"].append({"topic": {"id": "x"}, "overview_done": True})
        data = {"topic_plan": plan}
        if eid == "batch":
            data = {"formation_plan": plan, "formation_run": {"token": eid, "until": 1e11}}
        with store.transaction() as cur:
            cur.execute(
                """UPDATE add_jobs SET stage=%s,organize_result=organize_result||%s
                   WHERE episode_id=%s""",
                (5 if eid == "batch" else 4, json_value(data), eid),
            )
    _lease(store)

    def claim(client, eid):
        job = SimpleNamespace(episode_id=eid, lease_token=eid)
        run = SimpleNamespace(owner=eid, token=eid) if eid == "batch" else None
        return _claim_overviews(SimpleNamespace(store=client), plans[eid], job, run)

    with _claim_store(store) as first:
        assert set(claim(first, "first")["x"]) == set(OVERVIEW_FIELDS)
        with _claim_store(store) as peer:
            assert set(claim(peer, "peer")["y"]) == set(OVERVIEW_FIELDS)
        with pytest.raises(LockNotAvailable), _claim_store(store) as batch:
            claim(batch, "batch")
    assert claim(store, "batch") == {}
    with store.transaction() as cur:
        cur.execute("""UPDATE add_jobs SET organize_result=jsonb_set(organize_result,
            '{topic_plan,assignments,0,overview_fields}', '["topic_summary"]')
            WHERE episode_id='first'""")
    assert claim(store, "batch") == {"x": ["topic_summary"]}
