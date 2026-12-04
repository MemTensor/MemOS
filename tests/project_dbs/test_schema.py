"""PostgreSQL-only checks of postgres_init.sql constraints, run in a scratch schema."""

import pytest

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
        f"""INSERT INTO {S}.project_entries (id, topic_id, space_id, entry_type, status,
                parent_decision_id, content, chat_time)
            VALUES (%s, %s, 'sp', %s, %s, %s, 'c', now())""",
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
        "message_chunks",
        "messages",
        "project_entries",
        "spaces",
        "topics",
        "turns",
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
    insert = f"""INSERT INTO {S}.project_entries (id, topic_id, space_id, entry_type, status,
                     parent_decision_id, content, chat_time)
                 VALUES (%s, %s, 'sp', %s, %s, %s, 'c', now())"""
    violates(cur, "CheckViolation", insert, ("e1", "t1", "decision", 3, None))
    violates(cur, "CheckViolation", insert, ("e2", "t1", "decision", 1, None))  # orphan child
    violates(cur, "CheckViolation", insert, ("e3", "t1", "decision", 0, "d1"))  # active child
    violates(cur, "CheckViolation", insert, ("e4", "t1", "timeline", 2, None))  # conflict
    violates(cur, "CheckViolation", insert, ("e5", "t1", "note", 0, None))
    violates(cur, "ForeignKeyViolation", insert, ("e6", "t2", "decision", 1, "d1"))  # other topic
    cur.execute(f"DELETE FROM {S}.project_entries WHERE id = 'd1'")
    cur.execute(f"SELECT id FROM {S}.project_entries ORDER BY id")
    assert [r[0] for r in cur.fetchall()] == ["x1"]  # children cascaded


def test_entries_cascade_with_topic(cur):
    entry(cur, "d1")
    entry(cur, "a1", status=1, parent="d1")
    cur.execute(f"DELETE FROM {S}.topics WHERE id = 't1'")
    cur.execute(f"SELECT count(*) FROM {S}.project_entries")
    assert cur.fetchone()[0] == 0


def episode(c, episode_id, start, end, conversation="c1", topic=None):
    c.execute(
        f"""INSERT INTO {S}.episodes (id, space_id, conversation_key, message_seq_start,
                message_seq_end, topic_id, first_chat_time, last_chat_time)
            VALUES (%s, 'sp', %s, %s, %s, %s, now(), now())""",
        (episode_id, conversation, start, end, topic),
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
    cur.execute(f"DELETE FROM {S}.topics WHERE id = 't1'")
    cur.execute(f"SELECT topic_id FROM {S}.episodes WHERE id = 'e1'")
    assert cur.fetchone() == (None,)  # ON DELETE SET NULL keeps the Episode


def test_message_seq_unique_per_conversation(cur):
    insert = f"""INSERT INTO {S}.messages (project_id, conversation_key, message_id, message_seq,
                     role, content, chat_time, accept_time, task_id)
                 VALUES ('p', %s, %s, %s, 'user', 'hi', now(), now(), 't')"""
    cur.execute(insert, ("c1", "m1", 1))
    cur.execute(insert, ("c2", "m1", 1))
    violates(cur, "UniqueViolation", insert, ("c1", "m2", 1))
    violates(cur, "CheckViolation", insert.replace("'user'", "'bot'"), ("c1", "m3", 2))


def test_message_attachments_default_to_an_empty_array(cur):
    insert = f"""INSERT INTO {S}.messages (project_id, conversation_key, message_id, message_seq,
                     role, content, chat_time, accept_time, task_id{{}})
                 VALUES ('p', 'c', %s, %s, 'user', '', now(), now(), 't'{{}})"""
    cur.execute(insert.format("", ""), ("m1", 1))
    cur.execute(f"SELECT attachments FROM {S}.messages WHERE message_id = 'm1'")
    assert cur.fetchone() == ([],)
    cur.execute(insert.format(", attachments", ", %s::jsonb"), ("m2", 2, '[{"type": "image"}]'))
    violates(cur, "CheckViolation", insert.format(", attachments", ", %s::jsonb"),
             ("m3", 3, '{"type": "image"}'))  # fmt: skip
    violates(cur, "NotNullViolation", insert.format(", attachments", ", NULL"), ("m4", 4))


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
        domain="dev",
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


def test_existing_install_gets_the_previous_episode_index(cur):
    """An install from before idx_episodes_previous gets it on the next start; deleting an
    Episode then finds the rows that point to it (ON DELETE SET NULL) through the index."""
    from memos.project_dbs.postgres import install_schema, render_ddl

    cur.execute(f"DROP INDEX {S}.idx_episodes_previous")
    ddl = render_ddl(DIM, "simple", schema=S)
    assert install_schema(cur, ddl, schema=S) == "updated"
    cur.execute("SELECT to_regclass(%s)", (f"{S}.idx_episodes_previous",))
    assert cur.fetchone()[0] is not None
    assert install_schema(cur, ddl, schema=S) == "current"


def test_existing_install_builds_the_revised_topic_and_entry_indexes(cur):
    from memos.project_dbs.postgres import install_schema, render_ddl

    cur.execute(f"DROP INDEX {S}.idx_topics_space_updated, {S}.idx_entries_topic")
    cur.execute(
        f"""CREATE INDEX idx_entries_topic_chat ON {S}.project_entries
                (topic_id, entry_type, status, chat_time DESC, id)"""
    )
    assert install_schema(cur, render_ddl(DIM, "simple", schema=S), schema=S) == "updated"
    for name, present in (("idx_topics_space_last_chat", True), ("idx_entries_topic_chat", False),
                          ("idx_topics_space_updated", True), ("idx_entries_topic", True)):  # fmt: skip
        cur.execute("SELECT to_regclass(%s)", (f"{S}.{name}",))
        assert (cur.fetchone()[0] is not None) == present, name


def test_add_jobs_layout(cur):
    cur.execute(
        """SELECT column_name, data_type, column_default FROM information_schema.columns
           WHERE table_schema = %s AND table_name = 'add_jobs'
             AND column_name IN ('stage', 'attempt', 'domain_ids', 'lease_token', 'stage_events')
           ORDER BY column_name""",
        (S,),
    )
    assert [(r[0], r[1]) for r in cur.fetchall()] == [
        ("attempt", "integer"),
        ("lease_token", "text"),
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
    cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s AND tablename = 'add_jobs'",
                (S,))  # fmt: skip
    assert {r[0] for r in cur.fetchall()} == {
        "add_jobs_pkey", "uq_add_jobs_open", "idx_add_jobs_tasks", "idx_add_jobs_close_due",
        "idx_add_jobs_retry", "idx_add_jobs_staged", "idx_add_jobs_ready",
    }  # fmt: skip
    # Deleting an Episode removes its job and unlinks the Episodes that followed it.
    cur.execute(
        f"""INSERT INTO {S}.episodes (id, space_id, conversation_key, message_seq_start,
                message_seq_end, first_chat_time, last_chat_time)
            VALUES ('e1', 'sp', 'c', 1, 1, now(), now()), ('e2', 'sp', 'c', 2, 2, now(), now())"""
    )
    cur.execute(
        f"""UPDATE {S}.episodes SET previous_episode_id = 'e1' WHERE id = 'e2';
            INSERT INTO {S}.add_jobs (episode_id, space_id, conversation_key, user_id, task_ids,
                stage, accept_time)
            VALUES ('e1', 'sp', 'c', 'u', '{{t}}', 5, now()),
                   ('e2', 'sp', 'c', 'u', '{{t}}', 0, now())"""
    )
    cur.execute(f"DELETE FROM {S}.episodes WHERE id = 'e1'")
    cur.execute(
        f"""SELECT j.episode_id, e.previous_episode_id, j.stage
            FROM {S}.add_jobs j JOIN {S}.episodes e ON e.id = j.episode_id"""
    )
    assert cur.fetchall() == [("e2", None, 0)]


def test_existing_job_events_migrate_in_order(cur):
    from memos.project_dbs.postgres import install_schema, render_ddl

    cur.execute(
        f"""ALTER TABLE {S}.add_jobs DROP COLUMN stage_events, ADD COLUMN domain_ids TEXT[];
            CREATE TABLE {S}.add_episode_events (
                id BIGSERIAL PRIMARY KEY, episode_id TEXT NOT NULL, project_id TEXT NOT NULL,
                event TEXT NOT NULL, at TIMESTAMPTZ NOT NULL, stage TEXT, attempt INT,
                detail JSONB NOT NULL
            );
            INSERT INTO {S}.episodes (id, space_id, conversation_key, message_seq_start,
                    message_seq_end, first_chat_time, last_chat_time)
            VALUES ('e', 'sp', 'c', 1, 1, now(), now());
            INSERT INTO {S}.add_jobs (episode_id, space_id, conversation_key,
                    user_id, task_ids, accept_time)
            VALUES ('e', 'sp', 'c', 'u', '{{t}}', now());
            INSERT INTO {S}.add_episode_events
                    (episode_id, project_id, event, at, stage, attempt, detail)
            VALUES ('e', 'p', 'claimed', now(), 'segment', 0, '{{"token": "first"}}'),
                   ('e', 'p', 'opened', now() - INTERVAL '5 seconds', 'episode_open', NULL, '{{}}'),
                   ('e', 'p', 'stage_done', now(), 'segment', 0, '{{"run_ms": 10}}')"""
    )
    ddl = render_ddl(DIM, "simple", schema=S)
    assert install_schema(cur, ddl, schema=S) == "upgraded"
    cur.execute(f"SELECT stage_events FROM {S}.add_jobs WHERE episode_id = 'e'")
    events = cur.fetchone()[0]
    assert [event["event"] for event in events] == ["opened", "claimed", "stage_done"]
    assert events[1]["detail"] == {"token": "first"}
    assert events[2]["detail"] == {"run_ms": 10}
    cur.execute("SELECT to_regclass(%s)", (f"{S}.add_episode_events",))
    assert cur.fetchone() == (None,)
    assert install_schema(cur, ddl, schema=S) == "current"


def test_an_old_add_jobs_layout_is_left_alone(cur):
    """A deployed database keeps its add_jobs: the running Add pipeline still uses it."""
    from memos.project_dbs.postgres import install_schema, render_ddl

    cur.execute(f"DROP TABLE {S}.add_jobs")
    cur.execute(f"""CREATE TABLE {S}.add_jobs (episode_id text PRIMARY KEY, stage text NOT NULL)""")
    assert install_schema(cur, render_ddl(DIM, "simple", schema=S), schema=S) == "current"
    cur.execute(
        """SELECT data_type FROM information_schema.columns
           WHERE table_schema = %s AND table_name = 'add_jobs' AND column_name = 'stage'""",
        (S,),
    )
    assert cur.fetchone()[0] == "text"


def test_an_install_without_add_jobs_gets_it(cur):
    from memos.project_dbs.postgres import install_schema, render_ddl

    cur.execute(f"DROP TABLE {S}.add_jobs")
    ddl = render_ddl(DIM, "simple", schema=S)
    assert install_schema(cur, ddl, schema=S) == "updated"
    cur.execute("SELECT to_regclass(%s)", (f"{S}.idx_add_jobs_ready",))
    assert cur.fetchone()[0] is not None
    assert install_schema(cur, ddl, schema=S) == "current"


def test_message_chunks_layout(cur):
    insert = f"""INSERT INTO {S}.message_chunks (id, project_id, conversation_key, chunk_seq,
                     chunk_kind, prefix, message_seq_start, message_seq_end, source_refs, content,
                     token_count{{}})
                 VALUES (%s, 'p', 'c', %s, %s, 'tool=bash', %s, %s, %s::jsonb, 'error: boom', 3{{}})"""
    plain = insert.format("", "")
    cur.execute(plain, ("k1", 1, "tool", 1, 2, "[]"))
    cur.execute(
        f"""SELECT embed_status, embed_attempt, embedding, search_tsv @@ 'bash'::tsquery
            FROM {S}.message_chunks"""
    )
    assert cur.fetchone() == ("pending", 0, None, True)  # the prefix is searchable
    violates(cur, "UniqueViolation", plain, ("k2", 1, "tool", 3, 3, "[]"))
    violates(cur, "CheckViolation", plain, ("k3", 2, "image", 3, 3, "[]"))
    violates(cur, "CheckViolation", plain, ("k4", 3, "dialog", 4, 3, "[]"))
    violates(cur, "CheckViolation", plain, ("k5", 4, "dialog", 3, 3, "{}"))
    with_status = insert.format(", embed_status", ", %s")
    cur.execute(with_status, ("k6", 5, "tool", 5, 5, "[]", "skipped"))
    violates(cur, "CheckViolation", with_status, ("k7", 6, "tool", 6, 6, "[]", "queued"))
    cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = %s AND tablename = %s",
                (S, "message_chunks"))  # fmt: skip
    assert {r[0] for r in cur.fetchall()} == {
        "message_chunks_pkey", "message_chunks_project_id_conversation_key_chunk_seq_key",
        "idx_chunks_range", "idx_chunks_embedding", "idx_chunks_search_tsv", "idx_chunks_pending",
    }  # fmt: skip
