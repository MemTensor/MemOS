"""PostgreSQL-only checks of postgres_init.sql constraints, run in a scratch schema."""

import pytest

from memos.project_dbs.postgres_writer import forget_topics
from tests.project_dbs.conftest import DIM


S = "pm_ddl_test"


@pytest.fixture
def cur(pg_conn, scratch_schema):
    from memos.project_dbs.postgres import render_ddl

    scratch_schema(S)
    ddl = render_ddl(DIM, "simple", schema=S)
    with pg_conn.cursor() as c:
        c.execute(ddl)
        c.execute(ddl)  # idempotent
        c.execute(f"INSERT INTO {S}.spaces (id, project_id, space_name) VALUES ('sp', 'p', 'n')")
        for topic in ("t1", "t2"):
            c.execute(
                f"""INSERT INTO {S}.topics (id, space_id, topic_name, topic_summary,
                        topic_description, first_chat_time, last_chat_time)
                    VALUES (%s, 'sp', 'n', 's', 'd', now(), now())""",
                (topic,),
            )
        yield c


def entry(c, entry_id, entry_type="decision", status=0, parent=None, topic="t1"):
    c.execute(
        f"""INSERT INTO {S}.project_entries (id, topic_ids, space_id, entry_type, status,
                parent_decision_id, content, chat_time)
            VALUES (%s, ARRAY[%s], 'sp', %s, %s, %s, 'c', now())""",
        (entry_id, topic, entry_type, status, parent),
    )


def violates(c, error_name, sql, params=()):
    import psycopg2

    with pytest.raises(psycopg2.Error) as info:  # autocommit: nothing to roll back
        c.execute(sql, params)
    assert type(info.value).__name__ == error_name, info.value


def test_tables_and_defaults(cur):
    cur.execute(
        "SELECT table_name FROM information_schema.tables WHERE table_schema = %s "
        "ORDER BY table_name",
        (S,),
    )
    assert [r[0] for r in cur.fetchall()] == [
        "add_jobs",
        "episodes",
        "messages",
        "project_entries",
        "spaces",
        "topics",
    ]
    cur.execute(f"SELECT resource_bindings, formation_version, clear_time FROM {S}.spaces")
    assert cur.fetchone() == ([], 0, None)
    cur.execute(
        f"""SELECT conversation_ids, anchor_keys, version, extra,
                   create_time = update_time AND update_time = commit_time
            FROM {S}.topics WHERE id = 't1'"""
    )
    assert cur.fetchone() == ([], [], 1, {}, True)  # modification times default to now


@pytest.mark.parametrize("column", ["first_chat_time", "last_chat_time"])
def test_topic_chat_times_have_no_default(cur, column):
    violates(
        cur,
        "NotNullViolation",
        f"""INSERT INTO {S}.topics (id, space_id, topic_name, topic_summary,
                topic_description, {column}) VALUES ('t3', 'sp', 'n', 's', 'd', now())""",
    )


def test_entry_status_and_child_row_checks(cur):
    entry(cur, "d1")
    entry(cur, "a1", status=1, parent="d1")
    entry(cur, "c1", status=2, parent="d1")
    entry(cur, "x1", "experience", status=1)  # retired experience: no parent
    insert = f"""INSERT INTO {S}.project_entries (id, topic_ids, space_id, entry_type, status,
                     parent_decision_id, content, chat_time)
                 VALUES (%s, ARRAY[%s], 'sp', %s, %s, %s, 'c', now())"""
    violates(cur, "CheckViolation", insert, ("e1", "t1", "decision", 3, None))
    violates(cur, "CheckViolation", insert, ("e2", "t1", "decision", 1, None))  # orphan child
    violates(cur, "CheckViolation", insert, ("e3", "t1", "decision", 0, "d1"))  # active child
    violates(cur, "CheckViolation", insert, ("e4", "t1", "timeline", 2, None))  # conflict
    violates(cur, "CheckViolation", insert, ("e5", "t1", "note", 0, None))
    violates(
        cur, "ForeignKeyViolation", insert, ("e6", "t2", "decision", 1, "missing")
    )  # missing parent
    cur.execute(f"DELETE FROM {S}.project_entries WHERE id = 'd1'")
    cur.execute(f"SELECT id FROM {S}.project_entries ORDER BY id")
    assert [r[0] for r in cur.fetchall()] == ["x1"]  # children cascaded


def test_forgetting_the_last_topic_removes_entries_and_children(cur):
    entry(cur, "d1")
    entry(cur, "a1", status=1, parent="d1")
    forget_topics(cur, ["t1"], schema=S)
    cur.execute(f"DELETE FROM {S}.topics WHERE id = 't1'")
    cur.execute(f"SELECT count(*) FROM {S}.project_entries")
    assert cur.fetchone()[0] == 0


def episode(c, episode_id, start, end, conversation="c1", topic=None):
    c.execute(
        f"""INSERT INTO {S}.episodes (id, space_id, conversation_key, message_seq_start,
                message_seq_end, topic_ids, first_chat_time, last_chat_time)
            VALUES (%s, 'sp', %s, %s, %s, %s, now(), now())""",
        (episode_id, conversation, start, end, [topic] if topic else []),
    )


def test_episode_ranges_do_not_overlap(cur):
    episode(cur, "e1", 1, 5, topic="t1")
    episode(cur, "e2", 6, 6)  # adjacent is fine
    episode(cur, "e3", 3, 4, conversation="c2")  # another conversation
    insert = f"""INSERT INTO {S}.episodes (id, space_id, conversation_key, message_seq_start,
                     message_seq_end, first_chat_time, last_chat_time)
                 VALUES (%s, 'sp', 'c1', %s, %s, now(), now())"""
    violates(cur, "ExclusionViolation", insert, ("e4", 5, 7))
    violates(cur, "ExclusionViolation", insert, ("e5", 2, 3))
    violates(cur, "CheckViolation", insert, ("e6", 9, 8))
    forget_topics(cur, ["t1"], schema=S)
    cur.execute(f"DELETE FROM {S}.topics WHERE id = 't1'")
    cur.execute(f"SELECT topic_ids FROM {S}.episodes WHERE id = 'e1'")
    assert cur.fetchone() == ([],)  # the unfiled Episode remains


MESSAGE_ROW = f"""INSERT INTO {S}.messages (id, project_id, conversation_key, message_id,
    message_seq, turn_seq, chunk_seq, role, chunk_kind, prefix, source_path, source_start,
    source_end, content, token_count, attachment, chat_time, accept_time, task_id{{}})
    VALUES (%s, 'p', %s, %s, %s, 1, %s, %s, %s, 'tool=bash', '/content', %s, %s, 'error: boom',
            3, %s::jsonb, now(), now(), 't'{{}})"""


def message_row(c, row_id, chunk_seq, *, conversation="c1", seq=1, role="user", kind="dialog",
                start=0, end=11, attachment=None, extra="", values=()):  # fmt: skip
    c.execute(
        MESSAGE_ROW.format(extra, "".join(", %s" for _ in values)),
        (row_id, conversation, f"m{seq}", seq, chunk_seq, role, kind, start, end, attachment,
         *values),
    )  # fmt: skip


def test_message_rows_layout(cur):
    message_row(cur, "r1", 1)
    message_row(cur, "r2", 2)  # a second row of the same message
    message_row(cur, "r3", 1, conversation="c2")  # chunk_seq is per conversation
    cur.execute(
        f"""SELECT embed_status, embed_attempt, embedding, turn_embed_status, turn_embedding,
                   search_tsv @@ 'bash'::tsquery
            FROM {S}.messages WHERE id = 'r1'"""
    )
    assert cur.fetchone() == ("pending", 0, None, "pending", None, True)  # prefix searchable
    violates(cur, "UniqueViolation", MESSAGE_ROW.format("", ""),
             ("r4", "c1", "m1", 1, 1, "user", "dialog", 0, 1, None))  # fmt: skip
    with pytest.raises(Exception, match="role"):
        message_row(cur, "r5", 3, role="system")
    violates(cur, "CheckViolation", MESSAGE_ROW.format("", ""),
             ("r6", "c1", "m1", 1, 4, "user", "image", 0, 1, None))  # fmt: skip
    violates(
        cur,
        "CheckViolation",
        MESSAGE_ROW.format("", ""),
        ("r7", "c1", "m1", 1, 5, "user", "dialog", 5, 4, None),
    )  # start after end
    # Attachment rows, and only they, carry the attachment JSON.
    message_row(cur, "r8", 6, kind="attachment", attachment='{"status": "pending"}')
    violates(cur, "CheckViolation", MESSAGE_ROW.format("", ""),
             ("r9", "c1", "m1", 1, 7, "user", "attachment", 0, 0, None))  # fmt: skip
    violates(cur, "CheckViolation", MESSAGE_ROW.format("", ""),
             ("r10", "c1", "m1", 1, 8, "user", "dialog", 0, 1, '{}'))  # fmt: skip
    message_row(cur, "r11", 9, extra=", embed_status", values=("skipped",))
    violates(cur, "CheckViolation", MESSAGE_ROW.format(", embed_status", ", %s"),
             ("r12", "c1", "m1", 1, 10, "user", "dialog", 0, 1, None, "queued"))  # fmt: skip
    violates(cur, "CheckViolation", MESSAGE_ROW.format(", turn_embed_status", ", %s"),
             ("r13", "c1", "m1", 1, 11, "user", "dialog", 0, 1, None, "skipped"))  # fmt: skip
    cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s AND tablename = %s",
                (S, "messages"))  # fmt: skip
    assert {r[0] for r in cur.fetchall()} == {
        "messages_pkey", "messages_project_id_conversation_key_chunk_seq_key",
        "idx_messages_range", "idx_messages_message", "idx_messages_turn",
        "idx_messages_embedding", "idx_messages_turn_embedding", "idx_messages_search_tsv",
        "idx_messages_pending",
    }  # fmt: skip


def test_episode_content_is_empty_until_written(cur):
    episode(cur, "e1", 1, 2)
    cur.execute(f"SELECT content FROM {S}.episodes WHERE id = 'e1'")
    assert cur.fetchone() == (None,)


def test_required_extensions_include_btree_gist():
    from memos.project_dbs.postgres import required_extensions

    assert required_extensions("simple") == ["vector", "btree_gist"]
    assert required_extensions("zhparser") == ["vector", "btree_gist", "zhparser"]


def test_writer_and_reader_follow_a_custom_schema(cur):
    """Add installs the shared tables in its own schema and writes in its own transaction."""
    from datetime import datetime, timezone

    from memos.project_dbs.item import (
        ConflictCard,
        Decision,
        TopicChangeSet,
        TopicCreate,
        TopicUpdate,
    )
    from memos.project_dbs.postgres_rows import _ENTRY_COLS, entries_from_rows
    from memos.project_dbs.postgres_writer import write_change_set

    at = datetime(2026, 11, 19, tzinfo=timezone.utc)
    decision = Decision(
        content="A",
        chat_time=at,
        user_ids=["u"],
        conflicts=[ConflictCard(content="B", chat_time=at, user_ids=["v"])],
    )
    create = TopicCreate(
        topic_name="n",
        topic_summary="s",
        topic_description="d",
        entries=[decision],
        first_chat_time=at,
        last_chat_time=at,
    )
    (created,) = write_change_set(
        cur, TopicChangeSet(space_id="sp", accept_time=at, creates=[create]), schema=S
    )
    cur.execute(
        f"SELECT version, extra ? 'rank_time' FROM {S}.topics WHERE id = %s", (created.topic_id,)
    )
    assert cur.fetchone() == (1, True)
    cur.execute(
        f"SELECT {_ENTRY_COLS} FROM {S}.project_entries e WHERE e.parent_decision_id IS NULL"
    )
    (stored,) = entries_from_rows(cur, cur.fetchall(), with_children=True, schema=S)
    assert stored.conflicts[0].content == "B"
    update = TopicUpdate(topic_id=created.topic_id, expected_version=1, topic_summary="s2")
    write_change_set(cur, TopicChangeSet(space_id="sp", accept_time=at, updates=[update]), schema=S)
    cur.execute(f"SELECT topic_summary FROM {S}.topics WHERE id = %s", (created.topic_id,))
    assert cur.fetchone() == ("s2",)


def test_add_jobs_layout(cur):
    cur.execute(
        """SELECT column_name, data_type, column_default FROM information_schema.columns
           WHERE table_schema = %s AND table_name = 'add_jobs'
             AND column_name IN ('stage', 'attempt', 'failed_stage', 'domain_ids', 'lease_token',
                                 'stage_events', 'previous_episode_id')
           ORDER BY column_name""",
        (S,),
    )
    assert [(r[0], r[1]) for r in cur.fetchall()] == [
        ("attempt", "integer"),
        ("failed_stage", "smallint"),
        ("lease_token", "text"),
        ("previous_episode_id", "text"),
        ("stage", "smallint"),
        ("stage_events", "jsonb"),
    ]
    # The outcome is derived from stage, topic_ids and drafts, never stored.
    cur.execute(
        """SELECT 1 FROM information_schema.columns WHERE table_schema = %s
           AND table_name = 'add_jobs' AND column_name = 'outcome'""",
        (S,),
    )
    assert cur.fetchone() is None
    cur.execute(
        """SELECT pg_get_constraintdef(oid) FROM pg_constraint
           WHERE conname = 'add_jobs_stage_check' AND conrelid = %s::regclass""",
        (f"{S}.add_jobs",),
    )
    (check,) = cur.fetchone()
    assert "stage >= 0" in check and "stage <= 6" in check
    cur.execute(
        "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = %s AND tablename = 'add_jobs'",
        (S,),
    )
    indexes = dict(cur.fetchall())
    assert set(indexes) == {
        "add_jobs_pkey", "uq_add_jobs_open", "idx_add_jobs_tasks", "idx_add_jobs_close_due",
        "idx_add_jobs_retry", "idx_add_jobs_staged", "idx_add_jobs_ready",
        "idx_add_jobs_inflight", "idx_add_jobs_previous", "idx_add_jobs_formation_plan",
    }  # fmt: skip
    assert indexes["idx_add_jobs_formation_plan"].endswith(
        "(space_id, episode_id) WHERE (organize_result ? 'formation_plan'::text)"
    )
    # Deleting an Episode removes its job and unlinks the Episodes that followed it.
    cur.execute(
        f"""INSERT INTO {S}.episodes (id, space_id, conversation_key, message_seq_start,
                message_seq_end, first_chat_time, last_chat_time)
            VALUES ('e1', 'sp', 'c', 1, 1, now(), now()), ('e2', 'sp', 'c', 2, 2, now(), now())"""
    )
    cur.execute(
        f"""UPDATE {S}.episodes SET previous_episode_id = 'e1' WHERE id = 'e2';
            INSERT INTO {S}.add_jobs (episode_id, space_id, conversation_key, user_id, task_ids,
                stage, accept_time, previous_episode_id)
            VALUES ('e1', 'sp', 'c', 'u', '{{t}}', 5, now(), NULL),
                   ('e2', 'sp', 'c', 'u', '{{t}}', 0, now(), 'e1')"""
    )
    cur.execute(f"DELETE FROM {S}.episodes WHERE id = 'e1'")
    cur.execute(
        f"""SELECT j.episode_id, e.previous_episode_id, j.previous_episode_id, j.stage
            FROM {S}.add_jobs j JOIN {S}.episodes e ON e.id = j.episode_id"""
    )
    assert cur.fetchall() == [("e2", None, None, 0)]
