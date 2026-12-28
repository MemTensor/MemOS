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
