"""PostgreSQL statements shared by project storage and memory processing.

Use constants for fixed statements and builders for schema-qualified queries or
optional clauses. Only internal identifiers and SQL fragments go into f-strings.
Pass request values separately to the driver. Add uses a transaction-local
search_path, while the storage API names its schema explicitly.
"""

import re

from pathlib import Path
from typing import Any

from memos.project_dbs.exceptions import ProjectDBError
from memos.project_dbs.item import AddStage


# ---------- Schema installation and transactions ----------


SCHEMA = "project_memory"


INIT_SQL = Path(__file__).with_name("sql") / "postgres_init.sql"
# pg_advisory_lock key: only one instance runs the DDL when several start together.
_INIT_LOCK_KEY = 0x50524F4A  # "PROJ"

# Schema changes an existing install needs after `postgres_init.sql` moved on. Each entry runs
# once, in order, and is recorded in `<schema>.schema_migrations`; a fresh install runs the
# current DDL and records every version without running any of them.
MIGRATIONS: tuple[tuple[str, str], ...] = (
    (
        # An entry or an Episode may belong to several Topics: the single topic column becomes
        # an array. Dropping the old column also drops its foreign key, unique constraint and
        # index; the replacements are added here.
        "2026-12-08-topic-ids",
        """
ALTER TABLE project_memory.project_entries ADD COLUMN IF NOT EXISTS topic_ids TEXT[];
UPDATE project_memory.project_entries SET topic_ids = ARRAY[topic_id]
    WHERE topic_ids IS NULL AND topic_id IS NOT NULL;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'project_memory' AND table_name = 'project_entries'
                 AND column_name = 'topic_id') THEN
        ALTER TABLE project_memory.project_entries DROP COLUMN topic_id;
    END IF;
END $$;
ALTER TABLE project_memory.project_entries ALTER COLUMN topic_ids SET NOT NULL;
ALTER TABLE project_memory.project_entries
    DROP CONSTRAINT IF EXISTS project_entries_topic_ids_check;
ALTER TABLE project_memory.project_entries
    ADD CONSTRAINT project_entries_topic_ids_check CHECK (cardinality(topic_ids) > 0);
ALTER TABLE project_memory.project_entries
    DROP CONSTRAINT IF EXISTS project_entries_space_id_fkey;
ALTER TABLE project_memory.project_entries
    ADD CONSTRAINT project_entries_space_id_fkey
    FOREIGN KEY (space_id) REFERENCES project_memory.spaces (id) ON DELETE CASCADE;
ALTER TABLE project_memory.project_entries
    DROP CONSTRAINT IF EXISTS project_entries_parent_decision_id_fkey;
ALTER TABLE project_memory.project_entries
    ADD CONSTRAINT project_entries_parent_decision_id_fkey
    FOREIGN KEY (parent_decision_id)
    REFERENCES project_memory.project_entries (id) ON DELETE CASCADE;
DROP INDEX IF EXISTS project_memory.idx_entries_topic;
CREATE INDEX IF NOT EXISTS idx_entries_topic
    ON project_memory.project_entries USING gin (topic_ids);
DROP INDEX IF EXISTS project_memory.idx_entries_space_type;
CREATE INDEX IF NOT EXISTS idx_entries_space_type
    ON project_memory.project_entries (space_id, entry_type, status, chat_time);

ALTER TABLE project_memory.episodes
    ADD COLUMN IF NOT EXISTS topic_ids TEXT[] NOT NULL DEFAULT '{}';
UPDATE project_memory.episodes SET topic_ids = ARRAY[topic_id]
    WHERE topic_ids = '{}' AND topic_id IS NOT NULL;
DO $$ BEGIN
    IF EXISTS (SELECT 1 FROM information_schema.columns
               WHERE table_schema = 'project_memory' AND table_name = 'episodes'
                 AND column_name = 'topic_id') THEN
        ALTER TABLE project_memory.episodes DROP COLUMN topic_id;
    END IF;
END $$;
DROP INDEX IF EXISTS project_memory.idx_episodes_topic;
CREATE INDEX IF NOT EXISTS idx_episodes_topic
    ON project_memory.episodes USING gin (topic_ids);
""",
    ),
    (
        # A staged Episode's conclusions and lessons are written before Formation files the
        # Episode into a Topic: its entries carry no topic until then. The array stays NOT
        # NULL, but empty means "not filed yet" instead of being rejected.
        "topicless-entries",
        """
ALTER TABLE project_memory.project_entries
    DROP CONSTRAINT IF EXISTS project_entries_topic_ids_check;
ALTER TABLE project_memory.project_entries
    ALTER COLUMN topic_ids SET DEFAULT '{}';
""",
    ),
)


def required_extensions(text_search_parser: str) -> list[str]:
    """Extensions a privileged account must install before init: vector for the embedding
    columns, btree_gist for the episodes EXCLUDE constraint, zhparser when configured."""
    required = ["vector", "btree_gist"]
    if text_search_parser == "zhparser":
        required.append("zhparser")
    return required


def render_ddl(
    embedding_dimension: int, text_search_parser: str = "zhparser", schema: str = SCHEMA
) -> str:
    """postgres_init.sql with its placeholders filled; `schema` replaces project_memory
    (tests install into scratch schemas)."""
    if not re.fullmatch(r"[a-z_][a-z0-9_]*", schema):
        raise ValueError("Project memory schema names must be lowercase identifiers")
    if text_search_parser == "zhparser":
        create = (
            f"CREATE TEXT SEARCH CONFIGURATION {schema}.zh (PARSER = zhparser); "
            f"ALTER TEXT SEARCH CONFIGURATION {schema}.zh "
            "ADD MAPPING FOR n, v, a, i, e, l WITH simple;"
        )
    else:
        create = f"CREATE TEXT SEARCH CONFIGURATION {schema}.zh (COPY = simple);"
    # Guarded so a pre-existing configuration does not break init.
    text_search = (
        "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_ts_config c "
        "JOIN pg_namespace n ON n.oid = c.cfgnamespace "
        f"WHERE c.cfgname = 'zh' AND n.nspname = '{schema}') THEN {create} END IF; END $$;"
    )
    template = INIT_SQL.read_text(encoding="utf-8")
    for placeholder in ("{embedding_dimension}", "{text_search_config}"):
        if placeholder not in template:
            raise ProjectDBError(f"Placeholder {placeholder} missing in {INIT_SQL.name}")
    if schema != SCHEMA:
        template = re.sub(rf"\b{SCHEMA}\b", schema, template)
    return template.replace("{embedding_dimension}", str(int(embedding_dimension))).replace(
        "{text_search_config}", text_search
    )


def search_path(schema: str) -> Any:
    from psycopg2 import sql as pg

    return pg.SQL("SET LOCAL search_path TO {}, public").format(pg.Identifier(schema))


def create_schema(schema: str) -> Any:
    from psycopg2 import sql as pg

    return pg.SQL("CREATE SCHEMA {}").format(pg.Identifier(schema))


REGCLASS = "SELECT to_regclass(%s)"


def create_migration_table(schema: str) -> str:
    return f"""CREATE TABLE IF NOT EXISTS {schema}.schema_migrations (
        version      TEXT PRIMARY KEY,
        applied_time TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
    )"""


def migration_versions(schema: str) -> str:
    return f"SELECT version FROM {schema}.schema_migrations"


def record_migration(schema: str) -> str:
    return f"INSERT INTO {schema}.schema_migrations (version) VALUES (%s)"


def mark_migration_applied(schema: str) -> str:
    return record_migration(schema) + " ON CONFLICT DO NOTHING"


REPEATABLE_READ = "SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"


SET_TIMEOUT = "SET LOCAL statement_timeout = %s"


READ_TIMEOUT = "SELECT current_setting('statement_timeout')"


SAVEPOINT = "SAVEPOINT project_db_savepoint"


ROLLBACK = "ROLLBACK TO SAVEPOINT project_db_savepoint"


RELEASE = "RELEASE SAVEPOINT project_db_savepoint"


INSTALLED_EXTENSIONS = "SELECT extname FROM pg_extension WHERE extname = ANY(%s)"


LOCK_INIT = "SELECT pg_advisory_xact_lock(%s)"


HAS_TEXT_CONFIG = """SELECT 1 FROM pg_ts_config c JOIN pg_namespace n ON n.oid = c.cfgnamespace
WHERE c.cfgname = 'zh' AND n.nspname = %s"""


HAS_SCHEMA = "SELECT 1 FROM pg_namespace WHERE nspname = %s"


EMBEDDING_DIMENSION = """SELECT atttypmod FROM pg_attribute
WHERE attrelid = to_regclass(%s) AND attname = 'embedding'"""


READ_ONLY = "SET TRANSACTION READ ONLY"


# ---------- Add events and Episode views ----------


# organize_result reduced to its persistent keys; bind list(PERSISTENT_KEYS) as the parameter.
KEEP_PERSISTENT = """(SELECT COALESCE(jsonb_object_agg(kv.key, kv.value), '{}'::jsonb)
    FROM jsonb_each(COALESCE(organize_result, '{}'::jsonb)) kv WHERE kv.key = ANY(%s::text[]))"""

EPISODE_COLUMNS = """e.id, e.space_id, e.conversation_key, e.message_seq_start, e.message_seq_end, e.content,
       e.previous_episode_id, e.topic_ids, e.episode_summary, e.first_chat_time, e.last_chat_time,
       e.create_time, sp.project_id, j.user_id, j.task_ids, j.stage,
       j.attempt, j.accept_time, j.close_due_time, j.next_retry_time, j.drafts,
       j.organize_result, j.topic_ids AS receipt_topic_ids, j.error, j.update_time"""
# The tenant of an Episode is the project of its Space.
EPISODE_FROM = (
    "episodes e JOIN add_jobs j ON j.episode_id = e.id JOIN spaces sp ON sp.id = e.space_id"
)


def staged_jobs(alias: str = "") -> str:
    """The SQL predicate of a job in the Default Topic, as item.add_outcome derives "staged":
    finished, no Topic, drafts kept. `alias` qualifies the add_jobs columns."""
    prefix = f"{alias}." if alias else ""
    return (
        f"{prefix}stage = {int(AddStage.DONE)} AND {prefix}topic_ids = '{{}}' "
        f"AND {prefix}drafts <> '[]'::JSONB"
    )


RECORD_EVENT = """UPDATE add_jobs j SET stage_events = j.stage_events || jsonb_build_object(
        'event', %s::text, 'at', COALESCE(%s::timestamptz, clock_timestamp()),
        'stage', %s::text, 'attempt', %s::int, 'detail', %s::jsonb)
WHERE j.episode_id = %s AND (%s::text IS NULL OR EXISTS (
    SELECT 1 FROM spaces s WHERE s.id = j.space_id AND s.project_id = %s))"""


def read_space(lock: bool) -> str:
    return f"""SELECT s.*, s.clear_time AS cleared_at, s.last_formation_time AS last_formation_at,
           (SELECT COUNT(*) FROM add_jobs j
             WHERE j.space_id = s.id AND {staged_jobs("j")}
               AND (s.last_formation_time IS NULL
                    OR j.update_time > s.last_formation_time))
           AS staged_since_last_formation,
           clock_timestamp() AS commit_clock
    FROM spaces s WHERE s.id = %s {"FOR UPDATE OF s" if lock else ""}"""


STAGED_SPACE_IDS = f"SELECT DISTINCT space_id FROM add_jobs WHERE {staged_jobs()} ORDER BY space_id"


STAGED_COUNT = f"SELECT COUNT(*) AS n FROM add_jobs WHERE space_id = %s AND {staged_jobs()}"


UNFINISHED_EPISODES = f"""SELECT episode_id FROM add_jobs
WHERE space_id = %s AND stage BETWEEN {int(AddStage.SEGMENT)}
                               AND {int(AddStage.ORGANIZE_ENTRIES)}
ORDER BY episode_id"""


READ_STAGED = f"""SELECT {EPISODE_COLUMNS},
       (SELECT COUNT(DISTINCT m.message_seq) FROM messages m
         WHERE m.project_id = sp.project_id
           AND m.conversation_key = e.conversation_key
           AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
           AND m.role = 'user') AS turn_count,
       ARRAY(
           SELECT DISTINCT owner.value->>'user_id'
           FROM jsonb_each(j.organize_result->'task_owners') owner
           WHERE owner.value->>'user_id' IS NOT NULL
       ) AS speaker_ids,
       (SELECT m.agent_id FROM messages m
         WHERE m.project_id = sp.project_id
           AND m.conversation_key = e.conversation_key
           AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
           AND m.agent_id IS NOT NULL ORDER BY m.message_seq LIMIT 1) AS agent_id,
       p.topic_ids AS previous_topic_ids, pj.topic_ids AS previous_receipt,
       pj.organize_result->'staged' AS previous_staged
FROM {EPISODE_FROM}
  LEFT JOIN episodes p ON p.id = e.previous_episode_id
  LEFT JOIN add_jobs pj ON pj.episode_id = p.id
WHERE j.space_id = %s AND {staged_jobs("j")}
ORDER BY e.last_chat_time DESC, e.id LIMIT %s"""


def load_episode(lock: bool) -> str:
    return f"""SELECT {EPISODE_COLUMNS}, sp.instructions, sp.resource_bindings,
           sp.clear_time AS cleared_at, tp.topic_name
    FROM {EPISODE_FROM}
      LEFT JOIN LATERAL (
          SELECT topic_name FROM topics WHERE id = ANY(e.topic_ids)
          ORDER BY id LIMIT 1) tp ON true
    WHERE e.id = %s {"FOR UPDATE OF j" if lock else ""}"""


EPISODE_MESSAGES = """SELECT project_id, conversation_key, message_id, message_seq, turn_seq, chunk_seq,
       role, agent_id, tool_name, tool_call_id, source_path, source_start,
       source_end, content, attachment, chat_time, accept_time, task_id
FROM messages
WHERE project_id = %s AND conversation_key = %s AND message_seq BETWEEN %s AND %s
ORDER BY message_seq, chunk_seq"""


# ---------- Clear Space and remove Topics ----------


RESET_FORMATION = """UPDATE spaces SET clear_time = %s, last_formation_time = NULL,
       formation_version = formation_version + 1
WHERE id = %s"""


FAIL_PENDING_JOBS = f"""WITH pending AS (
    SELECT episode_id, stage FROM add_jobs
    WHERE space_id = %s AND stage BETWEEN {int(AddStage.EPISODE_OPEN)} AND {int(AddStage.ORGANIZE_ENTRIES)}
    FOR UPDATE
)
UPDATE add_jobs j SET stage = {int(AddStage.FAILED)}, failed_stage = pending.stage,
       close_due_time = NULL,
       next_retry_time = NULL, lease_token = NULL, lease_until = NULL,
       update_time = %s,
       error = %s::jsonb,
       organize_result = CASE WHEN pending.stage = {int(AddStage.EPISODE_OPEN)}
           THEN COALESCE(j.organize_result, '{{}}'::jsonb) || jsonb_build_object(
               'close', jsonb_build_object('reason', 'space_cleared',
                                           'at', %s::text))
           ELSE j.organize_result END
FROM pending WHERE j.episode_id = pending.episode_id
RETURNING j.episode_id AS id, j.attempt, pending.stage AS previous_stage"""


ARCHIVE_STAGED = f"""UPDATE add_jobs SET drafts = '[]'::JSONB, update_time = %s,
       organize_result = jsonb_set(organize_result, '{{staged,status}}',
                                   '"archived"'::jsonb)
WHERE space_id = %s AND {staged_jobs()}"""


REMOVE_SPACE_TOPICS = "DELETE FROM topics WHERE space_id = %s RETURNING id"


LOCK_SPACE_FOR_CLEAR = "SELECT clock_timestamp() AS cleared_at FROM spaces WHERE id = %s FOR UPDATE"


REMOVE_TOPICS = "DELETE FROM topics WHERE id = ANY(%s::text[]) RETURNING id, space_id"
