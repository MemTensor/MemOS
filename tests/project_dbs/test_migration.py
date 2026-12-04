"""PostgreSQL-only: the legacy layout (git 9e5b2f26) is migrated in place on init."""

import json

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from tests.project_dbs.conftest import DIM


LEGACY_SQL = Path(__file__).with_name("fixtures") / "legacy_postgres_init_v1.sql"
T = datetime(2026, 11, 18, 10, 0, tzinfo=timezone.utc)
# Add's own tables at 9e5b2f26 (memos.project_memory.add_layout.ADD_TABLES)
ADD_TABLES = """
CREATE TABLE {s}.add_space_state (
  space_id text PRIMARY KEY REFERENCES {s}.spaces (id) ON DELETE CASCADE,
  resource_bindings jsonb NOT NULL DEFAULT '[]', last_formation_at timestamptz,
  staged_since_last_formation int NOT NULL DEFAULT 0, formation_version bigint NOT NULL DEFAULT 0);
CREATE TABLE {s}.add_episode_events (
  id bigserial PRIMARY KEY, project_id text NOT NULL,
  episode_id text NOT NULL REFERENCES {s}.episodes (id) ON DELETE CASCADE,
  event text NOT NULL, at timestamptz NOT NULL, stage text, attempt int,
  detail jsonb NOT NULL DEFAULT '{{}}');
"""


def legacy_ddl(monkeypatch, schema: str) -> str:
    from memos.project_dbs import postgres

    monkeypatch.setattr(postgres, "INIT_SQL", LEGACY_SQL)
    ddl = postgres.render_ddl(DIM, "simple", schema=schema)
    monkeypatch.undo()
    return ddl


def j(value) -> str:
    return json.dumps(value)


def seed(cur, s: str) -> None:
    """Rows as the old storage and Add wrote them."""
    cur.execute(ADD_TABLES.format(s=s))
    cur.execute(
        f"""INSERT INTO {s}.spaces (id, project_id, space_name, cleared_at)
            VALUES ('sp', 'p', 'n', %s)""",
        (T - timedelta(days=1),),
    )
    cur.execute(f"INSERT INTO {s}.domains (id, space_id, domain) VALUES ('dm', 'sp', 'dev')")
    cur.execute(
        f"""INSERT INTO {s}.add_space_state VALUES ('sp', %s, %s, 2, 3)""",
        (j([{"repo": "memos"}]), T),
    )
    topic = f"""INSERT INTO {s}.topics (id, space_id, domain_id, topic_name, topic_summary,
                    topic_description, sources, extra, create_time, update_time)
                VALUES (%s, 'sp', 'dm', 'n', 's', 'd', %s, %s, %s, %s)"""
    cur.execute(
        topic,
        (
            "topic_old1",
            j([
                {"user_id": "alice", "agent_id": ["codex", "cc"], "conversation_id": "c1"},
                {"user_id": ["bob"], "conversation_id": "c2"},
                {"user_id": "alice", "agent_id": "codex"},
            ]),
            j({"committed_at": "2026-11-18T12:00:00+00:00", "last_commit_key": "k"}),
            T - timedelta(hours=5),
            T,
        ),
    )  # fmt: skip
    cur.execute(topic, ("topic_old2", "[]", "{}", T, T + timedelta(hours=1)))
    entry = f"""INSERT INTO {s}.project_entries (id, topic_id, space_id, entry_type, content,
                    time, user_ids, history, conflicts, extra)
                VALUES (%s, 'topic_old1', 'sp', %s, %s, %s, %s, %s, %s, %s)"""
    cur.execute(
        entry,
        (
            "d1", "decision", "Export daily.", T, ["alice"],
            j([
                {"content": "Export weekly.", "time": "2026-11-17T01:00:00+00:00",
                 "user_ids": ["alice"], "reason": "faster", "commit_key": "k0",
                 "source": {"message_id": "m0", "quote": "weekly"},
                 "change_source": {"message_id": "m2", "quote": "daily"}},
                {"content": "Export monthly.", "time": "", "user_ids": [], "reason": None},
            ]),
            j([{"content": "Export hourly.", "time": "2026-11-18T11:00:00+00:00",
                "user_ids": ["bob"], "source": {"message_id": "m3"}, "seq": 1}]),
            j({"source": {"conversation_id": "c1", "message_id": "m2"},
               "user_labels": {"alice": "Alice"}, "_member_stance_times": {}}),
        ),
    )  # fmt: skip
    card = {"task_intent": "Debug exports", "problem": "Rows lost", "principle": "Read code"}
    cur.execute(
        entry,
        ("x_low", "experience", "low", T, [], "[]", "[]",
         j({"card": card, "status": "verified", "confidence": 0.05})),
    )  # fmt: skip
    cur.execute(
        entry,
        ("x_ok", "experience", "ok", T, ["alice"], "[]", "[]",
         j({"card": card, "status": "candidate", "confidence": 0.5, "last_supported_at": "",
            "sources": [{"message_id": "m1", "chat_time": "", "segment_id": "e1",
                         "signal": "test", "quality_score": 0.7}]})),
    )  # fmt: skip
    cur.execute(entry, ("tl1", "timeline", "Shipped.", T, [], "[]", "[]", "{}"))
    message = f"""INSERT INTO {s}.messages (project_id, conversation_key, message_id,
                      conversation_id, turn_id, turn_seq, msg_seq, role, role_id, content,
                      chat_time, accepted_at, task_id, user_id, agent_id, content_sha256)
                  VALUES ('p', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'task1', 'alice',
                          %s, 'h')"""
    for row in (  # turn m1 (2 messages), turn m3 (1 message) in c1; one message in task:t9
        ("c1", "m1", "c1", "m1", 1, 1, "user", None, "hi", T, T, j("codex")),
        ("c1", "m2", "c1", "m1", 1, 2, "assistant", None, "ok", T + timedelta(minutes=1), T,
         j(["codex", "cc"])),
        ("c1", "m3", "c1", "m3", 2, 1, "user", "carol", "next", T + timedelta(minutes=5),
         T + timedelta(minutes=5), None),
        ("task:t9", "m9", None, "m9", 1, 1, "user", None, "solo", T, T, None),
    ):  # fmt: skip
        cur.execute(message, row)
    episode = f"""INSERT INTO {s}.episodes (id, space_id, project_id, conversation_key, user_id,
                      domains, previous_episode_id, state, opened_at, last_turn_at, closed_at,
                      stage, outcome, result, episode_summary, staged_status, staged_at,
                      moved_to_topic_id, staged_embedding)
                  VALUES (%s, 'sp', 'p', %s, 'alice', '{{dev}}', %s, 'extracted', %s, %s, %s,
                          'done', %s, %s, %s, %s, %s, %s, %s)"""
    vector = [1.0] + [0.0] * (DIM - 1)
    for row in (
        ("e1", "c1", None, T, T, T, "committed", j({"topic_ids": ["topic_old1"]}), "first",
         None, None, None, None),
        ("e2", "c1", "e1", T, T, T, "staged", j({"topic_ids": []}), "second", "moved", T,
         "topic_old2", vector),
        ("e_empty", "c1", None, T, T, T, "skipped", None, None, None, None, None, None),
    ):  # fmt: skip
        cur.execute(episode, row)
    turn = f"""INSERT INTO {s}.episode_turns (space_id, conversation_key, turn_id, project_id,
                   episode_id, turn_seq, message_count, task_id, user_id, chat_time, accepted_at)
               VALUES ('sp', 'c1', %s, 'p', %s, 1, %s, 'task1', 'alice', %s, %s)"""
    cur.execute(turn, ("m1", "e1", 2, T, T + timedelta(seconds=1)))
    cur.execute(turn, ("m3", "e2", 1, T, T + timedelta(minutes=5)))
    cur.execute(
        f"INSERT INTO {s}.add_episode_events (project_id, episode_id, event, at) "
        "VALUES ('p', 'e1', 'opened', now())"
    )


def fetch(cur, sql, params=()):
    cur.execute(sql, params)
    return cur.fetchall()


def test_legacy_layout_is_migrated_in_place(pg_conn, scratch_schema, monkeypatch):
    from memos.project_dbs.postgres import install_schema, is_legacy_layout, render_ddl

    s = scratch_schema("pm_legacy_test")
    pg_conn.autocommit = False
    try:
        with pg_conn.cursor() as cur:
            cur.execute(legacy_ddl(monkeypatch, s))
            seed(cur, s)
            assert is_legacy_layout(cur, s)
            assert install_schema(cur, render_ddl(DIM, "simple", schema=s), schema=s) == "migrated"
            assert not is_legacy_layout(cur, s)
            assert install_schema(cur, render_ddl(DIM, "simple", schema=s), schema=s) == "current"
            check_migrated(cur, s)
        pg_conn.commit()
    finally:
        pg_conn.rollback()
        pg_conn.autocommit = True


def check_migrated(cur, s: str) -> None:
    tables = fetch(
        cur,
        "SELECT table_name FROM information_schema.tables WHERE table_schema = %s",
        (s,),
    )
    assert {r[0] for r in tables} == {
        "spaces", "legacy_domains_v2", "topics", "project_entries", "messages", "message_chunks", "turns",
        "episodes",
        "add_jobs", "add_space_state", "legacy_add_episode_events_v1",
        "legacy_messages_v1", "legacy_episodes_v1", "legacy_episode_turns_v1",
    }  # fmt: skip
    # spaces
    assert fetch(
        cur,
        f"SELECT clear_time, resource_bindings, last_formation_time, formation_version "
        f"FROM {s}.spaces",
    ) == [(T - timedelta(days=1), [{"repo": "memos"}], T, 3)]
    # topics: ids kept, sources normalised, derived columns, commit_time, chat times
    rows = fetch(
        cur,
        f"""SELECT id, sources, conversation_ids, commit_time, extra, first_chat_time,
                   last_chat_time, create_time, update_time FROM {s}.topics ORDER BY id""",
    )
    (
        (t1, sources, ids, commit_time, extra, *times1),
        (t2, _, ids2, commit_time2, extra2, *times2),
    ) = rows
    assert (t1, t2) == ("topic_old1", "topic_old2")
    assert sources == [
        {"user_ids": ["alice"], "agent_id": "codex", "agent_ids": ["codex", "cc"],
         "conversation_id": "c1"},
        {"user_ids": ["bob"], "agent_id": None, "conversation_id": "c2"},
        {"user_ids": ["alice"], "agent_id": "codex"},
    ]  # fmt: skip
    assert ids == ["c1", "c2"] and ids2 == []
    assert commit_time == datetime(2026, 11, 18, 12, tzinfo=timezone.utc)
    assert commit_time2 == T + timedelta(hours=1)  # no committed_at: update_time
    assert extra["committed_at"] == "2026-11-18T12:00:00+00:00"
    assert extra["last_commit_key"] == "k" and "rank_time" in extra and "rank" in extra2
    assert extra["rank"]["total"] == 12 + 4 + 6 + 3
    # the old chat-time columns fill the conversation times; their values are kept
    assert times1 == [T - timedelta(hours=5), T, T - timedelta(hours=5), T]
    assert times2 == [T, T + timedelta(hours=1), T, T + timedelta(hours=1)]
    defaults = dict(fetch(
        cur,
        "SELECT column_name, column_default FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = 'topics' AND column_name LIKE '%%_time'",
        (s,),
    ))  # fmt: skip
    assert defaults["first_chat_time"] is None and defaults["last_chat_time"] is None
    assert defaults["create_time"] == defaults["update_time"] == "CURRENT_TIMESTAMP"
    # entries
    columns = {r[0] for r in fetch(
        cur,
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema = %s AND table_name = 'project_entries'",
        (s,),
    )}  # fmt: skip
    assert {"chat_time", "status", "parent_decision_id"} <= columns
    assert not {"time", "history", "conflicts"} & columns
    rows = fetch(
        cur,
        f"""SELECT status, content, chat_time, user_ids, extra FROM {s}.project_entries
            WHERE parent_decision_id = 'd1' ORDER BY status, content""",
    )
    assert rows == [
        (1, "Export monthly.", T, [], {}),  # unparseable time: the decision's time
        (1, "Export weekly.", datetime(2026, 11, 17, 1, tzinfo=timezone.utc), ["alice"],
         {"reason": "faster", "commit_key": "k0", "source": {"message_id": "m0", "quote": "weekly"},
          "change_source": {"message_id": "m2", "quote": "daily"}}),
        (2, "Export hourly.", datetime(2026, 11, 18, 11, tzinfo=timezone.utc), ["bob"],
         {"source": {"message_id": "m3"}, "seq": 1}),
    ]  # fmt: skip
    entries = dict(fetch(
        cur,
        f"SELECT id, jsonb_build_object('status', status, 'extra', extra) "
        f"FROM {s}.project_entries WHERE parent_decision_id IS NULL",
    ))  # fmt: skip
    assert entries["d1"]["extra"]["sources"] == [{"conversation_id": "c1", "message_id": "m2"}]
    assert "source" not in entries["d1"]["extra"]
    low = entries["x_low"]
    assert low["status"] == 1 and low["extra"]["exp_status"] == "verified"
    assert (low["extra"]["confidence"], low["extra"]["legacy_confidence"]) == (0.1, 0.05)
    ok = entries["x_ok"]
    assert ok["status"] == 0 and ok["extra"]["exp_status"] == "candidate"
    assert ok["extra"]["sources"] == [
        {"message_id": "m1", "segment_id": "e1", "episode_id": "e1", "signal": "test",
         "quality_score": 0.7}
    ]  # fmt: skip
    assert entries["tl1"]["status"] == 0
    # messages: message_seq per conversation and converted agent_id
    assert fetch(
        cur,
        f"""SELECT conversation_key, message_id, message_seq, agent_id, accept_time
            FROM {s}.messages ORDER BY conversation_key, message_seq""",
    ) == [
        ("c1", "m1", 1, "codex", T),
        ("c1", "m2", 2, "codex", T),
        ("c1", "m3", 3, None, T + timedelta(minutes=5)),
        ("task:t9", "m9", 1, None, T),
    ]
    # episodes: message_seq ranges, topic from result / moved_to_topic_id, chat times
    assert fetch(
        cur,
        f"""SELECT id, message_seq_start, message_seq_end, previous_episode_id, topic_id,
                   episode_summary, first_chat_time, last_chat_time, embedding IS NOT NULL,
                   create_time
            FROM {s}.episodes ORDER BY id""",
    ) == [
        ("e1", 1, 2, None, "topic_old1", "first", T, T + timedelta(minutes=1), False,
         T + timedelta(seconds=1)),
        ("e2", 3, 3, "e1", "topic_old2", "second", T + timedelta(minutes=5),
         T + timedelta(minutes=5), True, T + timedelta(minutes=5)),
    ]  # fmt: skip
    assert fetch(cur, f"SELECT count(*) FROM {s}.legacy_episodes_v1") == [(3,)]  # e_empty kept
    # Old events without jobs are retained in the backup.
    assert fetch(
        cur,
        """SELECT confrelid::regclass::text FROM pg_constraint
           WHERE conrelid = to_regclass(%s) AND contype = 'f'""",
        (f"{s}.legacy_add_episode_events_v1",),
    ) == [(f"{s}.episodes",)]
    # new constraints hold on migrated data
    cur.execute("SAVEPOINT c")
    with pytest.raises(Exception, match="check"):
        cur.execute(
            f"UPDATE {s}.project_entries SET parent_decision_id = NULL WHERE content = 'Export hourly.'"
        )
    cur.execute("ROLLBACK TO SAVEPOINT c")


def test_init_migrates_the_project_memory_schema(pg_db, pg_conn, monkeypatch):
    """End to end through PostgresProjectDB on the real schema name; the schema is rebuilt
    clean afterwards for the other tests sharing pg_db."""
    from memos.project_dbs.postgres import PostgresProjectDB

    with pg_conn.cursor() as cur:
        cur.execute("DROP SCHEMA project_memory CASCADE")
        cur.execute(legacy_ddl(monkeypatch, "project_memory"))
        seed(cur, "project_memory")
    store = PostgresProjectDB(pg_db.config)
    try:
        (topic,) = store.get_topics_detail(None, ["topic_old1"])
        assert [d.content for d in topic.decisions] == ["Export daily."]
        (d,) = topic.decisions
        assert [h.content for h in d.history] == ["Export weekly.", "Export monthly."]
        assert [c.content for c in d.conflicts] == ["Export hourly."]
        assert [e.id for e in topic.experiences] == ["x_ok"]  # x_low retired
        assert topic.sources[0].user_ids == ["alice"] and topic.sources[0].agent_id == "codex"
        assert store.get_entry(d.conflicts[0].id).id == "d1"
        assert store.get_entry("x_low") is None  # retired: not read by id
        page = store.list_topics("sp")
        assert [t.id for t in page.items] == ["topic_old2", "topic_old1"]  # update_time
        assert store.assert_spaces(["sp"])[0].clear_time == T - timedelta(days=1)
    finally:
        store.close()
        with pg_conn.cursor() as cur:
            cur.execute("DROP SCHEMA project_memory CASCADE")
        pg_db._init_schema()


def test_earlier_spec_install_is_upgraded(pg_conn, scratch_schema):
    """An install with messages.msg_seq and no turns table is brought up to date, once."""
    from memos.project_dbs.postgres import install_schema, render_ddl

    s = scratch_schema("pm_upgrade_test")
    ddl = render_ddl(DIM, "simple", schema=s)
    with pg_conn.cursor() as cur:
        cur.execute(ddl)
        cur.execute(f"ALTER TABLE {s}.messages RENAME COLUMN message_seq TO msg_seq")
        cur.execute(f"DROP TABLE {s}.turns")
        assert install_schema(cur, ddl, schema=s) == "upgraded"
        assert install_schema(cur, ddl, schema=s) == "current"
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = 'messages' AND column_name LIKE %s",
            (s, "%seq%"),
        )
        assert [row[0] for row in cur.fetchall()] == ["message_seq"]
        cur.execute("SELECT to_regclass(%s)", (f"{s}.turns",))
        assert cur.fetchone()[0] is not None


def test_install_without_message_attachments_gets_the_column(pg_conn, scratch_schema):
    """messages.attachments (images and files of a message) is added to an existing install,
    existing rows reading []."""
    from memos.project_dbs.postgres import install_schema, render_ddl

    s = scratch_schema("pm_attachments_test")
    ddl = render_ddl(DIM, "simple", schema=s)
    with pg_conn.cursor() as cur:
        cur.execute(ddl)
        cur.execute(f"ALTER TABLE {s}.messages DROP COLUMN attachments")
        cur.execute(
            f"""INSERT INTO {s}.messages (project_id, conversation_key, message_id, message_seq,
                    role, content, chat_time, accept_time, task_id)
                VALUES ('p', 'c', 'm', 1, 'user', 'hi', now(), now(), 't')"""
        )
        assert install_schema(cur, ddl, schema=s) == "upgraded"
        assert install_schema(cur, ddl, schema=s) == "current"
        cur.execute(f"SELECT attachments FROM {s}.messages")
        assert cur.fetchall() == [([],)]


def test_install_retires_legacy_message_columns_without_rewriting_source(pg_conn, scratch_schema):
    from memos.project_dbs.postgres import install_schema, render_ddl

    s = scratch_schema("pm_raw_message_upgrade")
    ddl = render_ddl(DIM, "simple", schema=s)
    with pg_conn.cursor() as cur:
        cur.execute(ddl)
        cur.execute(
            f"""ALTER TABLE {s}.messages
                ADD COLUMN IF NOT EXISTS role_id TEXT,
                ADD COLUMN IF NOT EXISTS role_name TEXT,
                ADD COLUMN IF NOT EXISTS experience_notes JSONB,
                ADD COLUMN IF NOT EXISTS chunk_map JSONB,
                ADD COLUMN IF NOT EXISTS content_sha256 TEXT NOT NULL DEFAULT 'old';
                INSERT INTO {s}.messages
                    (project_id, conversation_key, message_id, message_seq, role,
                     content, attachments, chat_time, accept_time, task_id)
                VALUES ('p', 'c', 'm1', 1, 'user', 'source', '[{{"type": "file"}}]', now(), now(), 't')"""
        )
        assert install_schema(cur, ddl, schema=s) == "upgraded"
        assert install_schema(cur, ddl, schema=s) == "current"
        cur.execute(f"SELECT to_jsonb(m) FROM {s}.messages m WHERE message_id = 'm1'")
        (row,) = cur.fetchone()
        assert (row["message_seq"], row["content"], row["attachments"]) == (
            1,
            "source",
            [{"type": "file"}],
        )
        assert (
            not {"content_sha256", "role_id", "role_name", "experience_notes", "chunk_map"}
            & row.keys()
        )


def test_install_without_message_chunks_gets_the_table(pg_conn, scratch_schema):
    from memos.project_dbs.postgres import install_schema, render_ddl

    s = scratch_schema("pm_chunks_test")
    ddl = render_ddl(DIM, "simple", schema=s)
    with pg_conn.cursor() as cur:
        cur.execute(ddl)
        cur.execute(f"DROP TABLE {s}.message_chunks")
        assert install_schema(cur, ddl, schema=s) == "upgraded"
        assert install_schema(cur, ddl, schema=s) == "current"
        cur.execute("SELECT to_regclass(%s)", (f"{s}.idx_chunks_pending",))
        assert cur.fetchone()[0] is not None


def test_add_jobs_copies_of_the_tenant_and_previous_episode_are_dropped(pg_conn, scratch_schema):
    """An install whose add_jobs still copies spaces.project_id and episodes.previous_episode_id
    loses both columns (with their foreign key and index); the rows stay."""
    from memos.project_dbs.postgres import install_schema, render_ddl

    s = scratch_schema("pm_job_copies_test")
    ddl = render_ddl(DIM, "simple", schema=s)
    with pg_conn.cursor() as cur:
        cur.execute(ddl)
        cur.execute(
            f"""ALTER TABLE {s}.add_jobs ADD COLUMN project_id TEXT NOT NULL DEFAULT 'p',
                    ADD COLUMN previous_episode_id TEXT
                        REFERENCES {s}.episodes (id) ON DELETE SET NULL;
                CREATE INDEX idx_add_jobs_previous ON {s}.add_jobs (previous_episode_id)
                    WHERE previous_episode_id IS NOT NULL;
                INSERT INTO {s}.spaces (id, project_id, space_name) VALUES ('sp', 'p', 'n');
                INSERT INTO {s}.episodes (id, space_id, conversation_key, message_seq_start,
                        message_seq_end, first_chat_time, last_chat_time)
                VALUES ('e1', 'sp', 'c', 1, 1, now(), now()), ('e2', 'sp', 'c', 2, 2, now(), now());
                INSERT INTO {s}.add_jobs (episode_id, project_id, space_id, conversation_key,
                        previous_episode_id, user_id, task_ids, stage, accept_time)
                VALUES ('e1', 'p', 'sp', 'c', NULL, 'u', '{{t}}', 5, now()),
                       ('e2', 'p', 'sp', 'c', 'e1', 'u', '{{t}}', 3, now())"""
        )
        assert install_schema(cur, ddl, schema=s) == "upgraded"
        assert install_schema(cur, ddl, schema=s) == "current"
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = 'add_jobs' "
            "AND column_name IN ('project_id', 'previous_episode_id')",
            (s,),
        )
        assert cur.fetchall() == []
        cur.execute("SELECT to_regclass(%s)", (f"{s}.idx_add_jobs_previous",))
        assert cur.fetchone() == (None,)
        cur.execute(f"SELECT episode_id, stage FROM {s}.add_jobs ORDER BY episode_id")
        assert cur.fetchall() == [("e1", 5), ("e2", 3)]


def test_add_jobs_outcome_is_derived_from_stage(pg_conn, scratch_schema):
    """An install that stored add_jobs.outcome loses the column: a failed job becomes stage 6,
    keeping the stage it failed at in error.stage, and the claim indexes lose the outcome."""
    import psycopg2

    from memos.project_dbs.postgres import install_schema, render_ddl

    s = scratch_schema("pm_job_stage_test")
    ddl = render_ddl(DIM, "simple", schema=s)
    with pg_conn.cursor() as cur:
        cur.execute(ddl)
        cur.execute(
            f"""ALTER TABLE {s}.add_jobs ADD COLUMN outcome TEXT NOT NULL DEFAULT 'pending';
                DROP INDEX {s}.idx_add_jobs_ready;
                DROP INDEX {s}.idx_add_jobs_staged;
                CREATE INDEX idx_add_jobs_stalled ON {s}.add_jobs (update_time)
                    WHERE stage BETWEEN 1 AND 4 AND outcome <> 'failed';
                CREATE INDEX idx_add_jobs_staged ON {s}.add_jobs (space_id, update_time)
                    WHERE outcome = 'staged';
                CREATE INDEX idx_add_jobs_ready ON {s}.add_jobs (stage, accept_time, episode_id)
                    WHERE stage BETWEEN 1 AND 4 AND outcome <> 'failed';
                INSERT INTO {s}.spaces (id, project_id, space_name) VALUES ('sp', 'p', 'n');
                INSERT INTO {s}.episodes (id, space_id, conversation_key, message_seq_start,
                        message_seq_end, first_chat_time, last_chat_time)
                VALUES ('e1', 'sp', 'c', 1, 1, now(), now()),
                       ('e2', 'sp', 'c', 2, 2, now(), now()),
                       ('e3', 'sp', 'c', 3, 3, now(), now());
                INSERT INTO {s}.add_jobs (episode_id, space_id, conversation_key, user_id,
                        task_ids, stage, outcome, error, accept_time)
                VALUES ('e1', 'sp', 'c', 'u', '{{t}}', 2, 'pending', NULL, now()),
                       ('e2', 'sp', 'c', 'u', '{{t}}', 3, 'failed',
                        '{{"type": "ModelError"}}', now()),
                       ('e3', 'sp', 'c', 'u', '{{t}}', 2, 'failed', NULL, now())"""
        )
        assert install_schema(cur, ddl, schema=s) == "upgraded"
        assert install_schema(cur, ddl, schema=s) == "current"
        cur.execute(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema = %s AND table_name = 'add_jobs' AND column_name = 'outcome'",
            (s,),
        )
        assert cur.fetchall() == []
        cur.execute(f"SELECT episode_id, stage, error FROM {s}.add_jobs ORDER BY episode_id")
        assert cur.fetchall() == [
            ("e1", 2, None),
            ("e2", 6, {"type": "ModelError", "stage": 3}),  # the failed error keeps its keys
            ("e3", 6, {"stage": 2}),
        ]
        with pytest.raises(psycopg2.Error) as info:  # autocommit: nothing to roll back
            cur.execute(f"UPDATE {s}.add_jobs SET stage = 7 WHERE episode_id = 'e1'")
        assert type(info.value).__name__ == "CheckViolation"
        cur.execute("SELECT to_regclass(%s)", (f"{s}.idx_add_jobs_stalled",))
        assert cur.fetchone() == (None,)
        cur.execute(
            "SELECT indexname, indexdef FROM pg_indexes WHERE schemaname = %s "
            "AND indexname IN ('idx_add_jobs_ready', 'idx_add_jobs_staged')",
            (s,),
        )
        definitions = dict(cur.fetchall())
        assert "outcome" not in definitions["idx_add_jobs_ready"]
        assert "stage >= 1" in definitions["idx_add_jobs_ready"]  # both of the literals
        assert "outcome" not in definitions["idx_add_jobs_staged"]
        assert "stage = 5" in definitions["idx_add_jobs_staged"]
        assert "drafts" in definitions["idx_add_jobs_staged"]


def test_organize_result_keys_move_to_their_spec_names(pg_conn, scratch_schema):
    """Jobs written before the table spec keep their S2 result and S3 plan: extraction splits
    into anchors and extract, attached_plan becomes topic_plan; other keys are untouched."""
    from memos.project_dbs.postgres import install_schema, render_ddl

    s = scratch_schema("pm_organize_keys_test")
    ddl = render_ddl(DIM, "simple", schema=s)
    anchor = {"anchor_id": "a1", "path": "src/a.py", "change_kind": "edit"}
    old = {
        "close": {"reason": "idle"},
        "extraction": {"at": "t0", "status": "ok", "anchors": [anchor], "anchor_keys": ["k"]},
        "attached_plan": {"assignments": [], "attachment": {"key": "episode:e1"}},
    }
    with pg_conn.cursor() as cur:
        cur.execute(ddl)
        cur.execute(
            f"""INSERT INTO {s}.spaces (id, project_id, space_name) VALUES ('sp', 'p', 'n');
                INSERT INTO {s}.episodes (id, space_id, conversation_key, message_seq_start,
                        message_seq_end, first_chat_time, last_chat_time)
                VALUES ('e1', 'sp', 'c', 1, 1, now(), now()),
                       ('e2', 'sp', 'c', 2, 2, now(), now());
                INSERT INTO {s}.add_jobs (episode_id, space_id, conversation_key, user_id,
                        task_ids, stage, organize_result, accept_time)
                VALUES ('e1', 'sp', 'c', 'u', '{{t}}', 4, %s, now()),
                       ('e2', 'sp', 'c', 'u', '{{t}}', 1, '{{"close": {{"reason": "idle"}}}}', now())""",
            (json.dumps(old),),
        )
        assert install_schema(cur, ddl, schema=s) == "upgraded"
        assert install_schema(cur, ddl, schema=s) == "current"
        cur.execute(f"SELECT episode_id, organize_result FROM {s}.add_jobs ORDER BY episode_id")
        assert cur.fetchall() == [
            (
                "e1",
                {
                    "close": {"reason": "idle"},
                    "anchors": [anchor],
                    "extract": {"at": "t0", "status": "ok"},
                    "topic_plan": old["attached_plan"],
                },
            ),
            ("e2", {"close": {"reason": "idle"}}),
        ]
