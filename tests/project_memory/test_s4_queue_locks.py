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
