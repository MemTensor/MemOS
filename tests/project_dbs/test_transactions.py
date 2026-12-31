"""PostgreSQL-only: transaction(), savepoint() and the cur parameter of the search methods."""

import json
import uuid

from contextlib import nullcontext
from time import monotonic
from unittest.mock import Mock, patch

import pytest

from memos.project_dbs.exceptions import QueryAbortedError
from tests.project_dbs.conftest import DIM


def _show(cur, name: str) -> str:
    cur.execute(f"SHOW {name}")
    return cur.fetchone()[0]


@pytest.fixture
def space(pg_db):
    space = pg_db.create_space(f"cur-{uuid.uuid4().hex}", "s")
    yield space.id
    pg_db.delete_space(space.id)


def test_transaction_is_one_snapshot_with_a_statement_timeout(pg_db):
    with pg_db.transaction(240) as cur:
        assert _show(cur, "transaction_isolation") == "repeatable read"
        assert _show(cur, "statement_timeout") == "240ms"
    with pg_db.transaction() as cur:
        assert _show(cur, "statement_timeout") == "0"


def test_search_runs_inside_the_given_transaction(pg_db, space):
    space_id = space
    topic_id = f"topic_{uuid.uuid4().hex}"
    with pytest.raises(RuntimeError), pg_db.transaction() as cur:
        cur.execute(
            """INSERT INTO project_memory.topics (id, space_id, topic_name,
                   topic_summary, topic_description, first_chat_time, last_chat_time)
               VALUES (%s, %s, 'uncommitted rollback', '', '', now(), now())""",
            (topic_id, space_id),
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
    space_id = space
    topic_id = f"topic_{uuid.uuid4().hex}"
    with pg_db.transaction(1000) as cur:
        # The vector dimension is checked only against a row that has a vector.
        cur.execute(
            """INSERT INTO project_memory.topics (id, space_id, topic_name,
                   topic_summary, topic_description, first_chat_time, last_chat_time, embedding)
               VALUES (%s, %s, 'n', '', '', now(), now(), %s::vector)""",
            (topic_id, space_id, str([1.0] * DIM)),
        )
        with pytest.raises(QueryAbortedError), pg_db.savepoint(cur, 500):
            pg_db.search_topics_by_embedding(cur, [space_id], [1.0] * (DIM + 1))  # bad dim
        (hit,) = pg_db.search_topics_by_embedding(cur, [space_id], [1.0] * DIM)
        assert hit.topic.id == topic_id  # the insert before the savepoint survived
        cur.connection.rollback()


def test_a_write_transaction_reads_committed(pg_db):
    with pg_db.transaction(snapshot=False) as tx:
        assert _show(tx, "transaction_isolation") == "read committed"


def test_search_savepoint_uses_two_control_round_trips_and_restores_nested_timeout(pg_db):
    from memos.project_dbs import postgres

    with pg_db.transaction(900) as cur:
        counted = Mock(wraps=cur)
        with patch.object(postgres, "tuple_cursor", return_value=nullcontext(counted)):
            with pg_db.savepoint(counted, 400):
                with pg_db.savepoint(counted, 200):
                    assert _show(cur, "statement_timeout") == "200ms"
                assert _show(cur, "statement_timeout") == "400ms"
            assert _show(cur, "statement_timeout") == "900ms"
        assert counted.execute.call_count == 4


def test_search_sql_error_includes_stage_budget_and_sqlstate_without_query_data(pg_db, space):
    from memos.project_dbs import pool
    from memos.project_dbs.pool import db_context, db_deadline

    with (
        patch.object(pool.timed_stage, "emit_now") as emit,
        db_context("search_project"),
        db_deadline(monotonic() + 2),
        pg_db.transaction(900) as cur,
    ):
        pg_db.search_topics_by_fulltext(cur, [space], "sensitive_term")
        with pytest.raises(QueryAbortedError), pg_db.savepoint(cur, 300):
            pg_db.search_topics_by_fulltext(cur, [space], "secret", top_k=2**70)
        with pytest.raises(QueryAbortedError), pg_db.savepoint(cur, 30):
            pool.execute_search(cur, "slow_read", "SELECT pg_sleep(1)")
        assert _show(cur, "statement_timeout") == "900ms"
    records = [c.kwargs for c in emit.call_args_list if c.args[1] == "search_sql"]
    assert len(records) == 1
    assert records[0]["scene"] == "search_project"
    events = json.loads(records[0]["statements"])
    events = [e for e in events if e["operation"] in ("topic_fulltext", "slow_read")]
    assert [e["result"] for e in events] == ["success", "error", "error"]
    assert [e["sqlstate"] for e in events[1:]] == ["22003", "57014"]
    for event in events:
        assert event["elapsed_ms"] >= 0
        assert 0 <= event["remaining_ms"] <= 2000
    assert "sensitive_term" not in str(emit.call_args_list)
    assert "secret" not in str(emit.call_args_list)


def test_consecutive_reads_restore_timeout_after_error_and_before_reuse(pg_db):
    from memos.project_dbs.postgres import SearchSavepoints

    with pg_db.transaction(900) as cur:
        reads = SearchSavepoints(cur)
        with reads.read(400):
            assert _show(cur, "statement_timeout") == "400ms"
        with pytest.raises(QueryAbortedError), reads.read(200):
            assert _show(cur, "statement_timeout") == "200ms"
            cur.execute("SELECT 1 / 0")
        assert _show(cur, "statement_timeout") == "900ms"
        with reads.read(300):
            assert _show(cur, "statement_timeout") == "300ms"
        with reads.read(500):
            assert _show(cur, "statement_timeout") == "500ms"
        reads.finish()
        assert _show(cur, "statement_timeout") == "900ms"
