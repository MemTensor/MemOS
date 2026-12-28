"""Exercise real transaction boundaries with the first writer still uncommitted."""

import pytest

from memos.project_memory.add_attachment import attach_plan
from tests.project_memory import test_add_commit
from tests.project_memory.test_add_attachment import attach, make_plan


store = test_add_commit.store


def _assigned(store, eid, topic):
    plan = make_plan(store, eid)
    plan["assignments"][0]["topic"] = topic
    return plan


def test_s3_only_serializes_registration_for_the_same_topic(store):
    from psycopg2.errors import LockNotAvailable

    for eid in ("a", "b"):
        attach(store, make_plan(store, eid), eid)
    a, b = store.read_topics("space")
    first, unrelated, same = (
        _assigned(store, eid, topic) for eid, topic in [("1", a), ("2", b), ("3", a)]
    )
    with store.transaction() as holder:
        attach_plan(holder, first, carrier_id="1")
        with store.transaction() as other:
            other.execute("SET LOCAL lock_timeout = '300ms'")
            attach_plan(other, unrelated, carrier_id="2")
        with pytest.raises(LockNotAvailable), store.transaction() as other:
            other.execute("SET LOCAL lock_timeout = '150ms'")
            attach_plan(other, same, carrier_id="3")
    assert store.load_episode("2")["topic_ids"] == [b["id"]]
    assert not store.load_episode("3")["topic_ids"]


@pytest.mark.parametrize("operation", ["attach", "resume", "claim", "plan", "defer"])
def test_formation_coordination_can_overlap_an_unrelated_s3(store, operation, monkeypatch):
    from contextlib import contextmanager

    from memos.project_memory.add_attachment import attach_formation, pending_formation_plans
    from memos.project_memory.formation_run import FormationPlanning, FormationRun

    plan = make_plan(store, "detached", standalone=True)
    ordinary = make_plan(store, "live")
    staged = store.read_staged("space")
    planner = FormationPlanning(store, "space", staged)
    if operation in {"resume", "claim"}:
        attached = attach_formation(store, plan)
    if operation in {"attach", "defer"}:
        assert planner.claim() is None
    transaction = store.transaction

    @contextmanager
    def limited():
        with transaction() as cur:
            cur.execute("SET LOCAL lock_timeout = '300ms'")
            yield cur

    with transaction() as holder:
        attach_plan(holder, ordinary, carrier_id="live")
        monkeypatch.setattr(store, "transaction", limited)
        if operation == "plan":
            assert planner.claim() is None
        elif operation == "attach":
            assert planner.attach(plan)["attachment"]["owner"] == "detached"
        elif operation == "defer":
            planner.defer(staged, "RETRY")
        elif operation == "resume":
            assert pending_formation_plans(store, "space") == [attached]
        else:
            assert FormationRun(store, attached).claim(False) == (attached, None)


def test_delayed_formation_cannot_rewind_last_formation_time(store):
    from datetime import timedelta

    from memos.project_memory.add_commit import _advance_formation

    now = store.read_space("space")["commit_clock"]
    with store.transaction() as cur:
        _advance_formation(cur, "space", now)
        _advance_formation(cur, "space", now - timedelta(seconds=1))
    assert store.read_space("space")["last_formation_time"] == now
