"""PostgreSQL-only: transaction(), savepoint() and the cur parameter of the search methods."""

import uuid

import pytest

from memos.project_dbs.exceptions import QueryAbortedError
from memos.project_dbs.item import Domain
from tests.project_dbs.conftest import DIM


def _show(cur, name: str) -> str:
    cur.execute(f"SHOW {name}")
    return cur.fetchone()[0]


@pytest.fixture
def space(pg_db):
    space, (domain,) = pg_db.create_space(
        f"cur-{uuid.uuid4().hex}", "s", domains=[Domain(domain="dev")]
    )
    yield space.id, domain.id
    pg_db.delete_space(space.id)


def test_transaction_is_one_snapshot_with_a_statement_timeout(pg_db):
    with pg_db.transaction(240) as cur:
        assert _show(cur, "transaction_isolation") == "repeatable read"
        assert _show(cur, "statement_timeout") == "240ms"
    with pg_db.transaction() as cur:
        assert _show(cur, "statement_timeout") == "0"


def test_search_runs_inside_the_given_transaction(pg_db, space):
    space_id, domain_id = space
    topic_id = f"topic_{uuid.uuid4().hex}"
    with pytest.raises(RuntimeError), pg_db.transaction() as cur:
        cur.execute(
            """INSERT INTO project_memory.topics (id, space_id, domain_id, topic_name,
                   topic_summary, topic_description, first_chat_time, last_chat_time)
               VALUES (%s, %s, %s, 'uncommitted rollback', '', '', now(), now())""",
            (topic_id, space_id, domain_id),
        )
        (hit,) = pg_db.search_topics_by_fulltext(cur, [space_id], "uncommitted")
        assert hit.topic.id == topic_id
        # Without cur the search runs in its own transaction and cannot see the row.
        assert pg_db.search_topics_by_fulltext(None, [space_id], "uncommitted") == []
        raise RuntimeError("roll back")
    assert pg_db.search_topics_by_fulltext(None, [space_id], "uncommitted") == []  # rolled back


def test_savepoint_timeout_aborts_only_the_block(pg_db):
    with pg_db.transaction(1000) as cur:
        with pg_db.savepoint(cur, 50):
            assert _show(cur, "statement_timeout") == "50ms"
        assert _show(cur, "statement_timeout") == "1s"  # restored after RELEASE
        with pytest.raises(QueryAbortedError), pg_db.savepoint(cur, 50):
            cur.execute("SELECT pg_sleep(0.5)")
        assert _show(cur, "statement_timeout") == "1s"
        cur.execute("SELECT 1")  # the transaction is still usable
        assert cur.fetchone() == (1,)


def test_savepoint_turns_rejected_input_into_query_aborted(pg_db, space):
    space_id, domain_id = space
    topic_id = f"topic_{uuid.uuid4().hex}"
    with pg_db.transaction(1000) as cur:
        # The vector dimension is checked only against a row that has a vector.
        cur.execute(
            """INSERT INTO project_memory.topics (id, space_id, domain_id, topic_name,
                   topic_summary, topic_description, first_chat_time, last_chat_time, embedding)
               VALUES (%s, %s, %s, 'n', '', '', now(), now(), %s::vector)""",
            (topic_id, space_id, domain_id, str([1.0] * DIM)),
        )
        with pytest.raises(QueryAbortedError), pg_db.savepoint(cur, 500):
            pg_db.search_topics_by_embedding(cur, [space_id], [1.0] * (DIM + 1))  # bad dim
        (hit,) = pg_db.search_topics_by_embedding(cur, [space_id], [1.0] * DIM)
        assert hit.topic.id == topic_id  # the insert before the savepoint survived
        cur.connection.rollback()


def test_a_write_transaction_reads_committed(pg_db):
    with pg_db.transaction(snapshot=False) as tx:
        assert _show(tx, "transaction_isolation") == "read committed"
