from __future__ import annotations

import os
import uuid

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.project_memory.add_acceptance import AddAcceptance, CloseRules
from memos.project_memory.add_algorithm import organize_staged, recall_candidates
from memos.project_memory.add_store import PostgresAddStore, json_value
from tests.project_memory.helpers import add_store_on, project_db_on, task_status


@pytest.fixture
def add_store():
    dsn = os.getenv("PG_TEST_DSN")
    if not dsn:
        pytest.skip("PG_TEST_DSN is required for the relational project memory tests")
    schema = f"test_add_{uuid.uuid4().hex}"
    store = add_store_on({"dsn": dsn, "schema_name": schema, "embedding_dimension": 3})
    try:
        yield store
    finally:
        with store.transaction() as cursor:
            cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
        store.pool.closeall()


def test_schema_and_rollback(add_store):
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT tablename FROM pg_tables WHERE schemaname = current_schema()")
        assert {row["tablename"] for row in cursor.fetchall()} == {
            "spaces",
            "topics",
            "project_entries",
            "add_jobs",
            "messages",
            "episodes",
        }

    with pytest.raises(ValueError, match="abort"), add_store.transaction() as cursor:
        cursor.execute(
            "INSERT INTO spaces (id, project_id, space_name) VALUES ('space-a', 'project-a', 'A')"
        )
        raise ValueError("abort")

    assert add_store.read_space("space-a") is None


def test_reads_follow_the_space_across_projects(add_store):
    """One store serves every project: reads go by Space, and each row keeps its own project."""
    with add_store.transaction() as cursor:
        for space, project in [("space-a", "project-a"), ("space-b", "project-b")]:
            cursor.execute(
                "INSERT INTO spaces (id, project_id, space_name) VALUES (%s, %s, %s)",
                (space, project, space),
            )
            cursor.execute(
                """INSERT INTO topics (id, space_id, topic_name, topic_summary,
                                       topic_description, first_chat_time, last_chat_time)
                   VALUES (%s, %s, 'Release', '', '', now(), now())""",
                (f"{space}-topic", space),
            )

    assert add_store.read_space("space-a")["project_id"] == "project-a"
    assert add_store.read_space("space-b")["project_id"] == "project-b"
    assert add_store.read_space("missing") is None
    assert [topic["id"] for topic in add_store.read_topics("space-a")] == ["space-a-topic"]
    assert add_store.read_topics("space-a", topic_ids=[]) == []
    assert [topic["id"] for topic in add_store.read_topics("space-b")] == ["space-b-topic"]


@pytest.mark.parametrize("moved", [False, True], ids=["committed", "moved"])
def test_formation_recalls_immediate_predecessor_and_the_receipt_follows_its_topic(
    add_store, project_db, moved
):
    with add_store.transaction() as cursor:
        cursor.execute(
            "INSERT INTO spaces (id, project_id, space_name) VALUES ('space-a', 'project-a', 'A')"
        )
        cursor.execute(
            """INSERT INTO topics (id, space_id, topic_name, topic_summary,
                                   topic_description, first_chat_time, last_chat_time)
               VALUES ('prior-topic', 'space-a', 'Database caching', '', '', now(), now()),
                      ('older-topic', 'space-a', 'Database logging', '', '', now(), now())"""
        )

    acceptance = AddAcceptance(add_store, CloseRules(max_turns=1), db=project_db)

    def accept(task_id):
        (eid,) = acceptance.accept(
            SimpleNamespace(
                project_id="project-a",
                task_id=task_id,
                user_id="member",
                space_ids=["space-a"],
                session_id="session",
                messages=[
                    {"message_id": task_id, "role": "user", "content": "Check the result."},
                    {"role": "assistant", "content": "Checked."},
                ],
            )
        ).closed_episode_ids
        return eid

    older_id = accept("older-task")
    prior_id = accept("original-task")
    staged_id = accept("follow-up-task")
    prior_topics = [] if moved else ["prior-topic"]
    with add_store.transaction() as cursor:

        def finish(episode_id, topic_ids, staged=None, summary=None):
            result = {"extract": {"at": "2026-11-19T00:00:00+00:00", "windows_done": 1}}
            if staged:
                result["staged"] = {"status": staged, "at": "2026-11-19T00:00:00+00:00"}
            # The outcome is derived: Topic ids mean committed; a staged Episode keeps drafts.
            cursor.execute(
                """UPDATE add_jobs SET stage = 5, topic_ids = %s,
                          drafts = CASE WHEN %s THEN '[{"kind": "decision"}]'::JSONB
                                        ELSE '[]'::JSONB END,
                          organize_result = organize_result || %s WHERE episode_id = %s""",
                (topic_ids, bool(staged), json_value(result), episode_id),
            )
            cursor.execute(
                "UPDATE episodes SET topic_ids = %s, episode_summary = %s WHERE id = %s",
                (list(topic_ids[:1]), summary, episode_id),
            )

        finish(older_id, ["older-topic"])
        finish(prior_id, prior_topics, staged="active" if moved else None)
        finish(staged_id, [], staged="active", summary="Follow-up notes")
    original_status = task_status(add_store, project_db, "original-task")
    assert original_status["memory_views"]["project"]["memory_ids"] == prior_topics
    if moved:
        # Formation moves the prior Episode: outcome committed, its Topic set, receipt kept.
        with add_store.transaction() as cursor:
            cursor.execute(
                """UPDATE add_jobs SET topic_ids = ARRAY['prior-topic'],
                          organize_result = organize_result
                              || '{"staged": {"status": "moved", "moved_to": "prior-topic"}}'
                   WHERE episode_id = %s""",
                (prior_id,),
            )
            cursor.execute(
                "UPDATE episodes SET topic_ids = ARRAY['prior-topic'] WHERE id = %s", (prior_id,)
            )

    (staged,) = add_store.read_staged("space-a")
    assert staged["id"] == staged_id
    assert staged["previous_episode_id"] == prior_id
    topics = add_store.read_topics("space-a")
    (direct,) = recall_candidates(add_store.load_episode(staged_id), topics)
    assert direct["id"] == "prior-topic"
    assert direct["recall"]["previous"]
    writer = Mock()
    # The previous Topic is recalled, then must still pass the ordinary S3 gate.
    next(t for t in topics if t["id"] == "prior-topic")["deliverable"] = "Database caching"
    writer.write.side_effect = [
        {"clusters": [], "remain_staged": [{"episode_id": staged_id, "reason": "existing_work"}]},
        {
            "attachments": [
                {
                    "topic_id": "prior-topic",
                    "same_deliverable": True,
                    "relationship": "same_work",
                    "positive_basis": "previous_episode",
                    "independently_deliverable": False,
                    "affects_existing_decisions": True,
                }
            ]
        },
    ]
    plan = organize_staged(
        writer, [staged], {"id": "space-a"}, topics, now=datetime.now(timezone.utc)
    )
    assert [args.args[0] for args in writer.write.call_args_list] == [
        "episode.formation",
        "episode.assign",
    ]
    existing = writer.write.call_args_list[0].args[2]["existing_topics"]
    assert {row["id"]: row["episode_ids"] for row in existing}["prior-topic"] == [staged_id]
    (assignment,) = plan["assignments"]
    assert assignment["topic"]["id"] == "prior-topic"
    assert [episode["id"] for episode in assignment["episodes"]] == [staged_id]
    # Moving the Episode files it: the derived outcome becomes committed because its Topic
    # ids are the receipt (a committed Episode always has them). The Task's status stays.
    after = task_status(add_store, project_db, "original-task")
    assert after["status"] == original_status["status"]
    assert after["memory_views"]["project"]["memory_ids"] == (
        ["prior-topic"] if moved else prior_topics
    )


def test_an_installed_zh_configuration_is_used_without_zhparser():
    dsn = os.getenv("PG_TEST_DSN")
    if not dsn:
        pytest.skip("PG_TEST_DSN is required for the relational project memory tests")
    from psycopg2 import connect

    with connect(dsn) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'zhparser'")
        if cursor.fetchone():
            # The database has the extension, so the missing-parser path cannot be exercised.
            pytest.skip("zhparser is installed in this database")
    schema = f"test_add_{uuid.uuid4().hex}"
    config = {"dsn": dsn, "schema_name": schema, "embedding_dimension": 3}
    pool = project_db_on(dsn, schema).pool
    with pytest.raises(RuntimeError, match="zhparser"):
        PostgresAddStore({**config, "text_search_parser": "zhparser"}, pool=pool)
    add_store_on({**config, "text_search_parser": "simple"}).pool.closeall()
    store = PostgresAddStore({**config, "text_search_parser": "zhparser"}, pool=pool)
    try:
        with store.transaction(readonly=True) as cursor:
            cursor.execute("SELECT to_regclass(%s) AS present", (f"{schema}.project_entries",))
            assert cursor.fetchone()["present"] is not None
    finally:
        with store.transaction() as cursor:
            cursor.execute(f'DROP SCHEMA "{schema}" CASCADE')
        store.pool.closeall()


def test_space_write_fence_locks_only_space_and_skips_formation_count(add_store):
    from psycopg2.errors import LockNotAvailable

    from memos.project_memory.add_store import read_space

    with add_store.transaction() as cur:
        cur.execute("INSERT INTO spaces(id, project_id, space_name) VALUES ('s', 'project', 'S')")
    with add_store.transaction() as cur:
        row = read_space(cur, "s", lock=True)
        assert row["commit_clock"] and row["clear_time"] is None
        with pytest.raises(LockNotAvailable), add_store.transaction() as other:
            other.execute("SELECT id FROM spaces WHERE id='s' FOR UPDATE NOWAIT")
        # Even a read of an empty add_jobs takes ACCESS SHARE until transaction end.
        cur.execute(
            "SELECT 1 FROM pg_locks WHERE pid=pg_backend_pid() AND relation='add_jobs'::regclass"
        )
        assert not cur.fetchone()
    assert add_store.read_space("s")["staged_since_last_formation"] == 0


def test_shared_space_fence_allows_formation_clock_but_excludes_clear(add_store):
    from psycopg2.errors import LockNotAvailable

    from memos.project_memory.add_store import read_space

    with add_store.transaction() as cur:
        cur.execute("INSERT INTO spaces(id, project_id, space_name) VALUES ('s', 'project', 'S')")
    with add_store.transaction() as cur:
        row = read_space(cur, "s", lock=True, shared=True)
        assert row["commit_clock"] and "staged_since_last_formation" not in row
        with add_store.transaction() as other:
            other.execute("SET LOCAL lock_timeout='300ms'")
            other.execute("UPDATE spaces SET last_formation_time=now() WHERE id='s'")
        with pytest.raises(LockNotAvailable), add_store.transaction() as other:
            other.execute("SELECT id FROM spaces WHERE id='s' FOR UPDATE NOWAIT")
