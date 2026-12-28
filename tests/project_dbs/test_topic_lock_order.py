"""PostgreSQL row order shared by manual edits and Add publishers."""

import time

from concurrent.futures import ThreadPoolExecutor

import pytest

from memos.project_dbs.exceptions import UpdateConflictError
from tests.project_dbs.conftest import add_topic


@pytest.fixture
def space(pg_db):
    sid = pg_db.create_space("topic-locks", "s").id
    yield sid
    pg_db.delete_space(sid)


def _wait_until_blocked(cur, future):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        cur.execute(
            """SELECT 1 FROM pg_locks WHERE NOT granted
               AND pg_backend_pid() = ANY(pg_blocking_pids(pid))"""
        )
        if cur.fetchone():
            return
        if future.done():
            future.result()
            pytest.fail("The alternative writer did not lock the Topic")
        time.sleep(0.01)
    pytest.fail("The alternative writer did not reach the Topic")


def test_decision_edit_waits_for_topic_before_touching_entry(pg_db, space):
    topic = add_topic(pg_db, space, "primary")
    other = add_topic(pg_db, space, "other")
    (decision,) = pg_db.list_entries(topic, "decision").items
    with ThreadPoolExecutor(1) as executor:
        with pg_db._tx() as cur:
            cur.execute("SELECT id FROM project_memory.topics WHERE id=%s FOR UPDATE", (topic,))
            edit = executor.submit(pg_db.update_decision, decision.id, decision.update_time, "new")
            _wait_until_blocked(cur, edit)
            # Taking the Entry here would close a deadlock if the edit held it already.
            cur.execute(
                "SELECT id FROM project_memory.project_entries WHERE id=%s FOR UPDATE NOWAIT",
                (decision.id,),
            )
            # A structural move can extend membership without changing the content timestamp.
            cur.execute(
                "UPDATE project_memory.project_entries SET topic_ids=%s WHERE id=%s",
                ([topic, other], decision.id),
            )
        with pytest.raises(UpdateConflictError):
            edit.result(timeout=5)
    assert pg_db.get_entry(decision.id).content == decision.content
    pg_db.update_decision(decision.id, decision.update_time, "fresh")
    assert pg_db.get_entry(decision.id).content == "fresh"


def test_topic_delete_waits_for_topic_before_touching_entries(pg_db, space):
    topic = add_topic(pg_db, space, "primary")
    (decision,) = pg_db.list_entries(topic, "decision").items
    with ThreadPoolExecutor(1) as executor:
        with pg_db._tx() as cur:
            cur.execute("SELECT id FROM project_memory.topics WHERE id=%s FOR UPDATE", (topic,))
            removal = executor.submit(pg_db.delete_topics, [topic])
            _wait_until_blocked(cur, removal)
            cur.execute(
                "SELECT id FROM project_memory.project_entries WHERE id=%s FOR UPDATE NOWAIT",
                (decision.id,),
            )
        removal.result(timeout=5)
    assert pg_db.get_entry(decision.id) is None
