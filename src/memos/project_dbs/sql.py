"""PostgreSQL statements shared by project storage and memory processing.

Use constants for fixed statements and builders for schema-qualified queries or
optional clauses. Only internal identifiers and SQL fragments go into f-strings.
Pass request values separately to the driver. Add uses a transaction-local
search_path, while the storage API names its schema explicitly.
"""

import json
import re

from pathlib import Path
from typing import Any

from pydantic import FiniteFloat, TypeAdapter

from memos.project_dbs.exceptions import ProjectDBError
from memos.project_dbs.item import AddJob, AddStage, EntryStatus, Message, TopicFilter
from memos.project_dbs.message_rows import (
    EXTRA_KEYWORD_BONUS,
    MAX_EXTRA_KEYWORDS,
    ROW_COLUMNS,
    message_rank_terms,
)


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


def for_schema(template: str, schema: str) -> str:
    """Render the default schema references in installation and migration SQL."""
    if schema == SCHEMA:
        return template
    return re.sub(rf"\b{SCHEMA}\b", schema, template)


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
    template = for_schema(template, schema)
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


DB_SAVEPOINT = "project_db_savepoint"


def savepoint(savepoint: str) -> str:
    return f"SAVEPOINT {savepoint}"


def rollback_to(savepoint: str) -> str:
    return f"ROLLBACK TO SAVEPOINT {savepoint}"


def release(savepoint: str) -> str:
    return f"RELEASE SAVEPOINT {savepoint}"


# Materialize the old setting before set_config changes it, even for nested savepoints.
BEGIN_READ = f"""{savepoint(DB_SAVEPOINT)};
    WITH previous AS MATERIALIZED (SELECT current_setting('statement_timeout') AS value)
    SELECT value, set_config('statement_timeout', %s, true) FROM previous"""
END_READ = f"{release(DB_SAVEPOINT)}; {SET_TIMEOUT}"
# Restore the transaction timeout before the next savepoint so a rollback restores it, too.
NEXT_READ = f"{END_READ}; {savepoint(DB_SAVEPOINT)}; {SET_TIMEOUT}"
ABORT_READ = f"{rollback_to(DB_SAVEPOINT)}; {release(DB_SAVEPOINT)}"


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


# Detached work is resumed from its durable plan. Planning errors remain eligible.
_AUTO_FORMATION = """NOT (COALESCE(j.organize_result, '{}'::jsonb) ? 'formation_plan')
    AND j.organize_result->'staged'->>'status' IS DISTINCT FROM 'moved'"""


_FORMATION_COUNT = f"""(SELECT COUNT(*) FROM add_jobs j
             WHERE j.space_id = s.id AND {staged_jobs("j")}
               AND {_AUTO_FORMATION}
               AND (s.last_formation_time IS NULL
                    OR j.update_time > s.last_formation_time
                    OR j.organize_result->'staged'->>'awaiting_formation'='true'))
           AS staged_since_last_formation,"""


def read_space(lock: bool, *, shared: bool = False) -> str:
    # Only the unlocked Formation scan needs the backlog count. Writers take this
    # lock before every publication, so avoid visiting add_jobs for the Space gate.
    mode = "FOR KEY SHARE OF s" if shared else "FOR UPDATE OF s"
    return f"""SELECT s.*, s.clear_time AS cleared_at, s.last_formation_time AS last_formation_at,
           {"" if lock else _FORMATION_COUNT}
           clock_timestamp() AS commit_clock
    FROM spaces s WHERE s.id = %s {mode if lock else ""}"""


STAGED_SPACE_IDS = f"SELECT DISTINCT space_id FROM add_jobs WHERE {staged_jobs()} ORDER BY space_id"


# Use immutable Episode creation times, independent of job retries and Topic moves.
RECENT_EPISODE_COUNT = """SELECT count(*) AS n FROM episodes
WHERE space_id = %s AND create_time > %s AND create_time <= %s"""


STAGED_COUNT = f"SELECT COUNT(*) AS n FROM add_jobs WHERE space_id = %s AND {staged_jobs()}"


UNFINISHED_EPISODES = f"""SELECT episode_id FROM add_jobs
WHERE space_id = %s AND stage BETWEEN {int(AddStage.SEGMENT)}
                               AND {int(AddStage.ORGANIZE_ENTRIES)}
ORDER BY episode_id"""


_QUEUED_AT = """COALESCE((j.organize_result->'staged'->>'last_attempt_at')::timestamptz,
                         (j.organize_result->'staged'->>'at')::timestamptz, j.accept_time)"""
_DEFERRED_ORDER = f"""CASE WHEN bool_or(j.organize_result->'staged'->>'deferred' = 'true') OVER ()
                           THEN {_QUEUED_AT} END"""


STAGED_EPISODE_IDS = f"""SELECT e.id
FROM episodes e JOIN add_jobs j ON j.episode_id = e.id
WHERE j.space_id = %s AND {staged_jobs("j")}
ORDER BY {_DEFERRED_ORDER}, e.last_chat_time DESC, e.id"""


_STAGED_ROWS = f"""SELECT {EPISODE_COLUMNS},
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
  AND (%s::text[] IS NULL OR e.id = ANY(%s::text[]))
"""
READ_STAGED = _STAGED_ROWS + "ORDER BY e.last_chat_time DESC, e.id LIMIT %s"

# Normally interleave first attempts and retries. While a failed batch is
# queued, use FIFO so it goes behind every waiting row but ahead of later arrivals.
_RETRY = "COALESCE((j.organize_result->'staged'->>'attempts')::int, 0) > 0"


def read_formation_batch(prioritize_fresh: bool) -> str:
    # Below the regular count threshold, a page of deferred work could hide
    # every eligible newcomer. Only first attempts have a participation hint.
    priority = (
        "j.organize_result->'staged'->'participant_topic_count' ASC NULLS LAST,"
        if prioritize_fresh
        else ""
    )
    return (
        _STAGED_ROWS
        + f"""
AND {_AUTO_FORMATION}
ORDER BY {priority} {_DEFERRED_ORDER},
    row_number() OVER (PARTITION BY {_RETRY} ORDER BY {_QUEUED_AT}, e.id),
    ({_RETRY}) LIMIT %s"""
    )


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


# ---------- Messages, conversation locks and Add acceptance ----------


# The columns of a messages row a Message takes; its two vectors are written and read on their own.
MESSAGE_FIELDS = tuple(
    name for name in Message.model_fields if name not in ("embedding", "turn_embedding")
)
MESSAGE_COLS = ", ".join(f"m.{name}" for name in MESSAGE_FIELDS)


LOCK_ADD_KEY = "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))"


def _messages(schema: str) -> str:
    return f"{schema}.messages" if schema else "messages"


def last_chunk(schema: str) -> str:
    return f"""SELECT COALESCE(MAX(chunk_seq), 0) AS last FROM {_messages(schema)}
    WHERE project_id = %s AND conversation_key = %s"""


def insert_message(schema: str) -> str:
    columns = ", ".join(MESSAGE_FIELDS)
    marks = ", ".join(["%s"] * len(MESSAGE_FIELDS))
    return f"INSERT INTO {_messages(schema)} ({columns}) VALUES ({marks})"


CURRENT_TIME = "SELECT clock_timestamp() AS current_time"


# The storage API keeps project_id fixed. Clear and delete take FOR UPDATE,
# while Formation can advance last_formation_time during Add.
LOCK_ACCEPTANCE_SPACES = """SELECT s.id, s.project_id, s.resource_bindings
FROM spaces s WHERE s.id = ANY(%s::text[])
ORDER BY s.id FOR KEY SHARE OF s"""


CONVERSATION_SEQUENCES = """SELECT COALESCE(MAX(message_seq), 0) AS last_seq,
       COALESCE(MAX(turn_seq), 0) AS last_turn
FROM messages WHERE project_id = %s AND conversation_key = %s"""


LOCK_OPEN_EPISODES = f"""SELECT j.episode_id AS id, j.space_id, j.accept_time, j.close_due_time,
       e.message_seq_start, e.message_seq_end, j.organize_result->'pending_turn' AS pending_turn
FROM add_jobs j JOIN episodes e ON e.id = j.episode_id
WHERE j.space_id = ANY(%s::text[]) AND j.conversation_key = %s
  AND j.stage = {int(AddStage.EPISODE_OPEN)} ORDER BY j.space_id FOR UPDATE OF j"""


# Match the vector writer's lock order. One changed xmin invalidates a concurrent
# projection of the entire Turn. Only legacy partial vectors need a wider reset.
INVALIDATE_TURN_VECTOR = """WITH prior AS (
    SELECT id, turn_embed_status FROM messages
    WHERE project_id = %s AND conversation_key = %s AND turn_seq = %s
    ORDER BY message_seq, chunk_seq FOR UPDATE
)
UPDATE messages m SET turn_embedding = NULL, turn_embed_status = 'pending',
       turn_embed_attempt = 0, update_time = clock_timestamp()
FROM prior WHERE m.id = prior.id
  AND (prior.turn_embed_status <> 'pending' OR m.id = (SELECT id FROM prior LIMIT 1))"""


TURN_TOOL_CALLS = """SELECT DISTINCT ON (tool_call_id) tool_call_id, tool_name, content
FROM messages
WHERE project_id = %s AND conversation_key = %s AND turn_seq = %s
  AND role = 'assistant' AND tool_call_id = ANY(%s::text[])
  AND source_path LIKE '/tool_calls/%%/function/arguments'
ORDER BY tool_call_id, message_seq DESC, chunk_seq DESC"""


EPISODE_VOLUME = """SELECT COUNT(DISTINCT field.turn_seq) AS turns,
       COALESCE(SUM(field.length), 0) AS size
FROM (SELECT m.turn_seq, m.message_seq, m.source_path,
             MAX(m.source_end) AS length
      FROM messages m
      WHERE m.project_id = %s AND m.conversation_key = %s
        AND m.message_seq BETWEEN %s AND %s
      GROUP BY m.turn_seq, m.message_seq, m.source_path) field"""


OPEN_EPISODE = f"""INSERT INTO episodes (id, space_id, conversation_key, message_seq_start,
                      message_seq_end, previous_episode_id, first_chat_time,
                      last_chat_time, create_time)
VALUES (%s, %s, %s, %s, %s, (
     SELECT e.id FROM episodes e
       JOIN add_jobs j ON j.episode_id = e.id
     WHERE e.space_id = %s AND e.conversation_key = %s
       AND j.stage <> {int(AddStage.EPISODE_OPEN)}
       AND e.message_seq_end < %s AND %s
     ORDER BY e.message_seq_end DESC LIMIT 1
), %s, %s, %s)
RETURNING previous_episode_id"""


OPEN_JOB = f"""INSERT INTO add_jobs (episode_id, previous_episode_id, space_id, conversation_key, user_id, task_ids,
                      stage, accept_time, close_due_time, organize_result,
                      update_time)
VALUES (%s, %s, %s, %s, %s, %s, {int(AddStage.EPISODE_OPEN)}, %s, %s, %s, %s)"""


EXTEND_EPISODE = """UPDATE episodes SET message_seq_end = %s,
       last_chat_time = GREATEST(last_chat_time, %s),
       first_chat_time = LEAST(first_chat_time, %s)
WHERE id = %s"""


EXTEND_JOB = """UPDATE add_jobs SET
   task_ids = CASE WHEN task_ids @> ARRAY[%(task)s]::text[] THEN task_ids
                   ELSE task_ids || ARRAY[%(task)s]::text[] END,
   organize_result = jsonb_set(jsonb_set(
       (organize_result - 'pending_turn') || %(tail)s::jsonb, ARRAY['task_ranges', %(task)s],
       jsonb_build_array(COALESCE(
           (organize_result->'task_ranges'->%(task)s->>0)::bigint, %(start)s),
           %(end)s::bigint)),
       ARRAY['task_owners', %(task)s],
       COALESCE(organize_result->'task_owners'->%(task)s, %(owner)s::jsonb)),
   close_due_time = %(due)s, update_time = %(now)s
WHERE episode_id = %(id)s"""


CLOSE_JOB = f"""UPDATE add_jobs SET stage = {int(AddStage.SEGMENT)}, close_due_time = NULL,
       organize_result = (COALESCE(organize_result, '{{}}'::jsonb) - 'pending_turn')
           || jsonb_build_object('close',
                  jsonb_build_object('reason', %s::text, 'at', %s::text)),
       update_time = %s
WHERE episode_id = %s AND stage = {int(AddStage.EPISODE_OPEN)}"""


RECORD_CLOSURE = """UPDATE add_jobs SET organize_result =
    (COALESCE(organize_result, '{}'::jsonb) - 'pending_turn') || jsonb_build_object('close',
        jsonb_build_object('reason', COALESCE(%s::text, organize_result#>>'{pending_turn,close_reason}',
            CASE WHEN accept_time + %s * interval '1 second' <= %s
                 THEN 'max_wait' ELSE 'idle' END),
            'at', %s::text))
WHERE episode_id = ANY(%s)
RETURNING episode_id, organize_result->'close'->>'reason' AS reason"""


SPACE_PROJECT = "SELECT project_id FROM spaces WHERE id = %s"


# ---------- Attachment parsing ----------


# Attachment parsing reads a Message without its vector processing state.
_ATTACHMENT_FIELDS = tuple(
    name
    for name in MESSAGE_FIELDS
    if name not in ("embed_status", "embed_attempt", "turn_embed_status", "turn_embed_attempt")
)
_ATTACHMENT_COLUMNS = ", ".join(_ATTACHMENT_FIELDS)


MESSAGE_ATTACHMENTS = f"""SELECT {_ATTACHMENT_COLUMNS} FROM messages
WHERE project_id = %s AND conversation_key = %s
  AND message_id = ANY(%s::text[]) AND attachment->>'status' = 'pending'
ORDER BY message_seq, chunk_seq"""


_PENDING_IN_EPISODE = """FROM episodes e JOIN spaces s ON s.id = e.space_id
  JOIN messages m ON m.project_id = s.project_id
   AND m.conversation_key = e.conversation_key
   AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
WHERE e.id = %s AND m.attachment->>'status' = 'pending'"""

EPISODE_ATTACHMENTS = f"""SELECT {", ".join(f"m.{name}" for name in _ATTACHMENT_FIELDS)}
{_PENDING_IN_EPISODE}
ORDER BY m.message_seq, m.chunk_seq"""


PENDING_ATTACHMENTS = f"""SELECT count(*) AS pending
{_PENDING_IN_EPISODE}"""


ATTACHMENT_CONTEXT = """SELECT content FROM messages
WHERE project_id = %s AND conversation_key = %s AND message_seq = %s
  AND source_path = '/content' ORDER BY chunk_seq"""


CLAIM_ATTACHMENT = """UPDATE messages SET attachment = attachment || jsonb_build_object(
           'attempt', %(next)s, 'error', NULL, 'update_time', %(now)s::text)
WHERE id = %(id)s AND attachment->>'status' = 'pending'
  AND COALESCE((attachment->>'attempt')::int, 0) = %(attempt)s
  AND (attachment->>'error' IS NOT NULL
       OR attachment->>'update_time' IS NULL
       OR (attachment->>'update_time')::timestamptz <= %(stale)s)"""


ATTACHMENT_CONVERSATION = "SELECT conversation_key FROM messages WHERE id = %s"


FINISH_ATTACHMENT = f"""UPDATE messages SET attachment = attachment || %(values)s::jsonb
   WHERE id = %(id)s AND attachment->>'status' = 'pending'
     AND (attachment->>'attempt')::int = %(attempt)s
RETURNING {_ATTACHMENT_COLUMNS}"""


REPLACE_PLACEHOLDER = """UPDATE messages SET chunk_kind = %s, prefix = %s, source_path = %s,
       source_start = %s, source_end = %s, content = %s, token_count = %s,
       attachment = %s, embed_status = %s, embed_attempt = 0,
       update_time = clock_timestamp()
WHERE id = %s"""


COPY_TURN_VECTOR = """UPDATE messages m SET turn_embedding = p.turn_embedding,
       turn_embed_status = p.turn_embed_status,
       turn_embed_attempt = p.turn_embed_attempt
FROM messages p
WHERE p.id = %s AND m.id = ANY(%s::text[])"""


# ---------- Topic and entry columns, filters and row lookups ----------


_TOPIC_NAMES = (
    "id",
    "space_id",
    "topic_name",
    "topic_summary",
    "topic_description",
    "sources",
    "first_chat_time",
    "last_chat_time",
    "create_time",
    "update_time",
    "version",
    "anchors",
)
_ENTRY_NAMES = (
    "id",
    "topic_ids",
    "space_id",
    "entry_type",
    "status",
    "parent_decision_id",
    "content",
    "chat_time",
    "user_ids",
    "extra",
    "version",
    "create_time",
    "update_time",
)


_TOPIC_COLS = ", ".join(f"t.{name}" for name in _TOPIC_NAMES)
# Projection stamps are private to the Add index, not entry attributes.
_ENTRY_COLS = ", ".join(
    "e.extra - '_projection_key' AS extra" if name == "extra" else f"e.{name}"
    for name in _ENTRY_NAMES
)


_RANGE_OPS = (("eq", "="), ("gt", ">"), ("gte", ">="), ("lt", "<"), ("lte", "<="))

# Topic order of get/memory: latest conversation first, stable for paging.
TOPIC_ORDER = "t.last_chat_time DESC, t.id"


def _timeline_position(alias: str) -> str:
    """Break chat-time ties before paging. JSON numbers preserve numeric source order."""
    extra = f"{alias}.extra"
    return f"""CASE WHEN {alias}.entry_type = 'timeline' AND {extra}->>'message_seq' IS NOT NULL
        THEN jsonb_build_array({extra}->>'conversation_id', {extra}->'message_seq',
                               {extra}#>'{{source_refs,0,source_path}}',
                               {extra}#>'{{source_refs,0,start}}') END"""


# Entry order of get/memory (list_entries, and the list_topics preview pick): latest
# chat_time first, stable for paging.
RECENT_ORDER = f"e.chat_time DESC, {_timeline_position('e')} NULLS FIRST, e.id"
CHRONOLOGICAL_ORDER = f"e.chat_time, {_timeline_position('e')} NULLS FIRST, e.id"


def filters_sql(
    filters: list[TopicFilter] | None, params: list[Any], columns: dict[str, str]
) -> str:
    """' AND (OR of AND groups)' over the mapped columns; '' when unfiltered.
    columns maps the filter fields create_time / update_time to SQL expressions."""

    def predicate(group: TopicFilter) -> str:
        conditions = []
        for field, column in columns.items():
            time_range = getattr(group, field)
            if time_range is not None:
                for op, sql_op in _RANGE_OPS:
                    value = getattr(time_range, op)
                    if value is not None:
                        conditions.append(f"{column} {sql_op} %s")
                        params.append(value)
        conditions.extend(predicate(child) for child in group.all_of or [])
        if group.any_of is not None:
            alternatives = " OR ".join(predicate(child) for child in group.any_of)
            conditions.append(f"({alternatives or 'FALSE'})")
        return "(" + " AND ".join(conditions) + ")" if conditions else "TRUE"

    return " AND (" + " OR ".join(map(predicate, filters)) + ")" if filters else ""


TOPIC_TIME_COLUMNS = {"create_time": "t.create_time", "update_time": "t.update_time"}
MESSAGE_TIME_COLUMNS = {"create_time": "m.create_time", "update_time": "m.update_time"}
ENTRY_TIME_COLUMNS = {"create_time": "e.create_time", "update_time": "e.update_time"}


def decision_children(schema: str) -> str:
    return f"""SELECT {_ENTRY_COLS} FROM {schema}.project_entries e
    WHERE e.parent_decision_id = ANY(%s)
    ORDER BY e.chat_time, e.id """


# Old, non-Add Topic rows have no publication marker. Hide only Add reservations.
_PENDING = "(t.extra ? 'created_by_episode_id' AND t.extra->>'committed_at' IS NULL)"


def _public_ids(schema: str, alias: str) -> str:
    return f"""ARRAY(SELECT member FROM unnest({alias}.topic_ids) AS member
       WHERE NOT EXISTS (SELECT 1 FROM {schema}.topics t WHERE t.id=member AND {_PENDING}))"""


def _public_entry(schema: str) -> str:
    return _ENTRY_COLS.replace("e.topic_ids", _public_ids(schema, "e") + " AS topic_ids")


def entries_by_id(schema: str) -> str:
    return f"SELECT {_public_entry(schema)} FROM {schema}.project_entries e WHERE e.id = ANY(%s)"


# ---------- Add Topic snapshots and candidate ranking ----------


SPACE_TOPICS = "t.space_id = %s"
SELECTED_TOPICS = SPACE_TOPICS + " AND t.id = ANY(%s::text[])"


def add_topics(where: str) -> str:
    return f"""SELECT {_TOPIC_COLS}, t.extra, t.embedding::text AS embedding, t.commit_time,
        CASE WHEN (t.embedding <#> t.embedding) < 0 THEN t.extra->>'topic_projection_key' END AS projection_key
    FROM topics t JOIN spaces s ON s.id = t.space_id
    WHERE {where} ORDER BY {TOPIC_ORDER}"""


CURRENT_SCHEMA = "SELECT current_schema()"


def _progress_statement(row: str, *, strip_spaces: bool = False) -> str:
    content = f"{row}.content"
    if strip_spaces:
        # Remove ordinary spaces cheaply before the regex handles the other
        # POSIX whitespace characters, including tabs and newlines.
        content = f"replace({content}, ' ', '')"
    return f"rtrim(regexp_replace({content}, '[[:space:]]+', '', 'g'), '。.!！')"


def _visible_progress(schema: str, alias: str = "e") -> str:
    """Exclude legacy Decision mirrors before counting, ranking or loading Topic facts.

    A sourced report can recur after a reversal. Only collapse the same evidence,
    retaining the old text fallback when neither row has source coordinates.
    """
    table = f"{schema}.project_entries" if schema else "project_entries"

    # Keep NOT EXISTS outside the OR so Postgres can use a hash anti-join on
    # (space, statement) instead of rescanning the Topic for each Timeline row.
    return f"""({alias}.entry_type <> 'timeline' OR NULLIF({alias}.extra->>'derived_from', '') IS NULL)
        AND NOT EXISTS (
            SELECT 1 FROM {table} prior
            WHERE {alias}.entry_type = 'timeline'
              AND prior.space_id = {alias}.space_id AND prior.status = {int(EntryStatus.ACTIVE)}
              AND (prior.topic_ids && {alias}.topic_ids
                   OR (cardinality({alias}.topic_ids) = 0 AND cardinality(prior.topic_ids) = 0
                       AND prior.extra->>'episode_id' = {alias}.extra->>'episode_id'))
              AND (prior.entry_type = 'decision' OR (
                  prior.entry_type = 'timeline'
                  AND NULLIF(prior.extra->>'derived_from', '') IS NULL
                  AND NULLIF(prior.extra->>'episode_id', '') = {alias}.extra->>'episode_id'
                  AND (prior.extra->'source_refs') IS NOT DISTINCT FROM ({alias}.extra->'source_refs')
                  AND (prior.chat_time, prior.id) < ({alias}.chat_time, {alias}.id)))
              AND {_progress_statement("prior")} = {_progress_statement(alias)}
        )"""


# Add reads only filed rows. An entry shared with a non-selected Topic may be
# covered there too, so include those peers before filtering individual entry IDs.
# A duplicate in ANY membership hides the row in every membership.
_ADD_SELECTED = """SELECT e.* FROM project_entries e
    WHERE e.topic_ids && %s AND e.parent_decision_id IS NULL
      AND (e.status = %s OR (e.entry_type = 'experience' AND e.status = %s))
      AND (e.entry_type <> 'timeline' OR NULLIF(e.extra->>'derived_from', '') IS NULL)"""


def _add_visibility(selected: str, *, whole_space: bool = False) -> str:
    peers = (
        ""
        if whole_space
        else """
        UNION ALL
        SELECT id, space_id, topic_ids, entry_type, content, chat_time, extra
        FROM project_entries
        WHERE status=0 AND (entry_type='decision' OR
            (entry_type='timeline' AND NULLIF(extra->>'derived_from','') IS NULL))
          AND topic_ids && ARRAY(SELECT DISTINCT unnest(topic_ids) FROM selected
                                 WHERE cardinality(topic_ids)>1 AND entry_type='timeline')
          AND id NOT IN (SELECT id FROM selected)"""
    )
    return f"""WITH selected AS MATERIALIZED ({selected}), peers AS (
        SELECT id, space_id, topic_ids, entry_type, content, chat_time, extra
        FROM selected WHERE entry_type IN ('timeline','decision'){peers}
    ), progress AS (
        SELECT id, space_id, unnest(topic_ids) AS member, entry_type, chat_time,
            {_progress_statement("p")} AS statement, extra->>'episode_id' AS episode,
            extra->'source_refs' AS refs FROM peers p
    ), {_rank_progress()}"""


def _rank_progress(*, include_unfiled: bool = False) -> str:
    # Preserve the original (chat_time, id) tie-break and JSONB source identity.
    # dense_rank also tolerates a repeated membership in a legacy topic_ids array.
    group = "space_id, member, statement"
    if include_unfiled:
        group += ", unfiled_episode"
    return f"""ranked AS (
        SELECT id, entry_type, episode,
            bool_or(entry_type='decision') OVER (
                PARTITION BY {group}) AS mirror,
            dense_rank() OVER (
                PARTITION BY {group}, episode, refs
                ORDER BY chat_time, id) AS occurrence
        FROM progress
    ), hidden AS (
        SELECT id FROM ranked WHERE entry_type='timeline'
          AND (mirror OR (NULLIF(episode,'') IS NOT NULL AND occurrence>1))
    )"""


COMMIT_TOPIC_HEADERS = f"""SELECT t.id, t.space_id, t.topic_name, t.topic_summary,
    t.topic_description, t.version, t.extra, t.embedding IS NOT NULL AS embedding
    FROM topics t WHERE {SELECTED_TOPICS}"""


_ADD_PROJECTION_KEY = """CASE WHEN e.extra ? '_projection_key' AND (e.embedding <#> e.embedding) < 0
             THEN e.extra->>'_projection_key' END AS projection_key"""


COMMIT_ENTRY_CHECKS = f"""{_add_visibility(_ADD_SELECTED)}
    SELECT e.id, e.topic_ids, e.entry_type, e.status, e.version, {_ADD_PROJECTION_KEY},
        CASE WHEN e.entry_type='decision' THEN e.content END AS content,
        CASE WHEN e.entry_type='experience' THEN e.extra#>>'{{card,problem}}' END AS problem,
        CASE WHEN e.entry_type='experience' THEN
            COALESCE(e.extra#>>'{{card,apply_steps}}', e.extra#>>'{{card,principle}}')
        END AS apply_steps
    FROM selected e WHERE e.id NOT IN (SELECT id FROM hidden)"""


def add_entries(restrict_ids: bool) -> str:
    entry_filter = "AND e.id = ANY(%s)" if restrict_ids else ""
    return f"""{_add_visibility(_ADD_SELECTED)}
    SELECT {_ENTRY_COLS}, {_ADD_PROJECTION_KEY}
    FROM selected e WHERE e.id NOT IN (SELECT id FROM hidden)
    {entry_filter} ORDER BY {CHRONOLOGICAL_ORDER} COLLATE "C" """


# S3 needs all visible parent IDs (explicit references need not be recent),
# but only the last five progress texts. Reverse the exact Add order, including
# the source position for equal timestamps. Exclude unfiled rows.
_RECALL_ROWS = """SELECT id, space_id, topic_ids, entry_type, content, chat_time, extra
    FROM project_entries WHERE space_id=%s AND cardinality(topic_ids)>0
    AND parent_decision_id IS NULL AND (status=0 OR (entry_type='experience' AND status=1))
    AND (entry_type <> 'timeline' OR NULLIF(extra->>'derived_from','') IS NULL)"""

RECALL_SIGNALS = f"""{_add_visibility(_RECALL_ROWS, whole_space=True)}, signals AS (
    SELECT member, array_agg(e.id) AS entry_ids,
        (array_agg(e.content ORDER BY e.chat_time DESC, {_timeline_position("e")} DESC NULLS LAST,
                   e.id COLLATE "C" DESC) FILTER (WHERE e.entry_type='timeline'))[1:5] AS latest
    FROM selected e CROSS JOIN LATERAL unnest(e.topic_ids) member
    WHERE e.id NOT IN (SELECT id FROM hidden) GROUP BY member
)
SELECT t.id, t.space_id, t.topic_name, t.topic_summary, t.topic_description, t.anchors, t.sources,
       t.extra->'created_by_episode_id' AS created_by_episode_id,
       t.extra->'committed_at' AS committed_at, signals.entry_ids, signals.latest
FROM topics t LEFT JOIN signals ON signals.member=t.id
WHERE t.space_id=%s ORDER BY {TOPIC_ORDER}"""


MARK_TOPICS = """UPDATE topics SET extra = extra || %s::jsonb
                        || CASE WHEN %s THEN
                               jsonb_build_object('committed_at', clock_timestamp())
                           ELSE '{}'::jsonb END
WHERE id = ANY(%s::text[])"""


RANK_TOPICS_TEXT = """SELECT t.id FROM topics t
WHERE t.space_id = %s
  AND t.search_tsv @@ websearch_to_tsquery(%s::regconfig, %s)
ORDER BY ts_rank(t.search_tsv, websearch_to_tsquery(%s::regconfig, %s)) DESC, t.id
LIMIT %s"""


MISSING_SUMMARY_VECTOR = """SELECT e.episode_summary,
    j.organize_result #>> '{extract,embedding,key}' AS key
FROM episodes e JOIN add_jobs j ON j.episode_id=e.id JOIN spaces s ON s.id=e.space_id
WHERE e.space_id=%s AND e.id=%s AND j.stage=5 AND e.embedding IS NULL
    AND (s.clear_time IS NULL OR s.clear_time < j.accept_time)
    AND j.organize_result #>> '{extract,embedding,status}'='failed'"""
LOCK_MISSING_SUMMARY_VECTOR = MISSING_SUMMARY_VECTOR + " FOR UPDATE OF j, e"


READ_SUMMARY_VECTOR = """SELECT e.embedding::text AS vector FROM episodes e
JOIN add_jobs j ON j.episode_id = e.id
WHERE e.id = %s AND e.space_id = %s AND e.episode_summary = %s
  AND j.organize_result #>> '{extract,embedding,status}' = 'ready'
  AND j.organize_result #>> '{extract,embedding,key}' = %s"""

# The caller already holds the job. Only publish metadata for the exact text updated.
RESTORE_SUMMARY_VECTOR = """WITH restored AS (
    UPDATE episodes SET embedding = %s::vector
    WHERE id = %s AND space_id = %s AND episode_summary = %s RETURNING id)
UPDATE add_jobs j SET organize_result = jsonb_set(j.organize_result, '{extract,embedding}', %s::jsonb)
FROM restored WHERE j.episode_id = restored.id"""


RANK_TOPICS_VECTOR = """SELECT t.id FROM topics t
WHERE t.space_id = %s AND t.embedding IS NOT NULL
ORDER BY t.embedding <=> %s::vector, t.id LIMIT %s"""


# ---------- Topic assignment and Formation ----------


BOUND_ASSIGNMENTS = """SELECT e.id, ARRAY(SELECT t.id FROM topics t
                   WHERE t.id = ANY(e.topic_ids) AND t.space_id = e.space_id) AS topic_ids
FROM episodes e
JOIN add_jobs j ON j.episode_id=e.id
JOIN spaces s ON s.id=e.space_id
WHERE e.space_id=%s AND e.id=ANY(%s)
  AND (s.clear_time IS NULL OR s.clear_time < j.accept_time)"""


FORMATION_PLANS = """SELECT episode_id, organize_result->'formation_plan' AS plan FROM add_jobs
WHERE space_id=%s AND organize_result ? 'formation_plan'
AND (%s::text[] IS NULL OR episode_id = ANY(%s::text[]))
ORDER BY episode_id FOR UPDATE"""


RECONCILE_PLAN = """UPDATE add_jobs SET organize_result=(organize_result - 'formation_plan') || %s::jsonb
WHERE episode_id=%s AND space_id=%s
  AND organize_result->'formation_plan'->'attachment'->>'key'=%s"""


FORMATION_SPACES = """SELECT DISTINCT space_id FROM add_jobs
WHERE organize_result ? 'formation_plan' ORDER BY space_id"""


HAS_FORMATION_PLAN = """SELECT id FROM spaces WHERE id=%s AND EXISTS(
    SELECT 1 FROM add_jobs WHERE space_id=%s AND organize_result ? 'formation_plan')
FOR KEY SHARE"""


MERGE_ORGANIZE_RESULT = """UPDATE add_jobs SET organize_result = organize_result || %s::jsonb
WHERE episode_id = %s"""


# ---------- Entry commits and Episode receipts ----------


# A removal from one S4 snapshot only unlinks that Topic if the entry is
# still in another Topic. Keep child memberships in step with their parent.
DETACH_SHARED_ENTRIES = """WITH detached AS (
    UPDATE project_entries SET topic_ids=array_remove(topic_ids, %(topic)s),
        version=version+1, update_time=clock_timestamp()
    WHERE space_id=%(space)s AND id=ANY(%(ids)s) AND status=0
      AND %(topic)s=ANY(topic_ids) AND cardinality(topic_ids)>1
    RETURNING id, topic_ids
), children AS (
    UPDATE project_entries c SET topic_ids=d.topic_ids, version=c.version+1,
        update_time=clock_timestamp()
    FROM detached d WHERE c.parent_decision_id=d.id AND c.space_id=%(space)s
)
SELECT id FROM detached"""


# Count a matching projection as complete without writing it a second time.
# Lock it through commit so the caller's row count still fences the entire batch.
SET_ENTRY_VECTORS = """WITH checked AS (
    SELECT v.*, (e.content=COALESCE(v.new_content, v.expected_content)
                 AND e.extra->>'_projection_key'=v.key AND e.embedding=v.vector) IS TRUE AS ready
    FROM jsonb_to_recordset(%s::jsonb) AS v(id text, version bigint, expected_content text,
                                           new_content text, key text, vector vector)
    JOIN project_entries e ON e.id=v.id
    WHERE e.space_id=%s AND %s = ANY(e.topic_ids) AND e.parent_decision_id IS NULL
      AND e.status=0 AND e.version=v.version
    FOR UPDATE OF e
), repaired AS (
    UPDATE project_entries AS e
    SET content = COALESCE(v.new_content, e.content), embedding = v.vector,
        extra = e.extra || jsonb_build_object('_projection_key', v.key)
    FROM checked v
    WHERE e.id=v.id AND e.content=v.expected_content AND NOT v.ready
    RETURNING e.id
)
SELECT id FROM repaired UNION ALL SELECT id FROM checked WHERE ready"""


SET_VECTOR_MODEL = """UPDATE topics SET extra = extra || jsonb_build_object('topic_embedding_model_id', %s::text)
WHERE id = %s"""


RETAINED_VECTORS = """SELECT id, content, embedding::text AS vector,
    extra->>'_projection_key' AS projection_key FROM project_entries
WHERE %s = ANY(topic_ids) AND id = ANY(%s) AND embedding IS NOT NULL"""


# Follow only the affected families. Physical parents include conflicts and
# flattened history. Logical links also reach split successors and retained rules.
# UNION over IDs terminates even with reciprocal links.
DECISION_WRITE_SCOPE = """WITH RECURSIVE family(id) AS (
    SELECT unnest(%(ids)s::text[])
    UNION
    SELECT edge.id FROM family f
    JOIN project_entries e ON e.id=f.id AND e.space_id=%(space)s AND e.entry_type='decision'
    CROSS JOIN LATERAL (
        SELECT e.parent_decision_id::text AS id
        UNION ALL SELECT e.extra->>'successor_id'
        UNION ALL SELECT value FROM jsonb_each_text(e.extra->'topic_successors')
        UNION ALL SELECT jsonb_array_elements_text(
            e.extra->'partial_replacement'->'retained_ids')
        UNION ALL SELECT child.id FROM project_entries child
            WHERE child.space_id=e.space_id AND child.parent_decision_id=e.id
            AND child.entry_type='decision'
    ) edge WHERE edge.id IS NOT NULL
)
SELECT e.id, e.topic_ids FROM family f JOIN project_entries e ON e.id=f.id
WHERE e.space_id=%(space)s AND e.entry_type='decision'"""


LOCK_PUBLICATION_ENTRIES = """SELECT id, topic_ids FROM project_entries
WHERE space_id=%s AND id=ANY(%s::text[]) ORDER BY id FOR UPDATE"""


LOCK_BATCH_JOBS = """SELECT episode_id FROM add_jobs WHERE space_id=%s AND episode_id=ANY(%s)
ORDER BY episode_id FOR UPDATE"""


BOUND_TOPICS = """SELECT t.id FROM topics t WHERE t.space_id=%s AND t.id=ANY(%s)
ORDER BY t.id FOR UPDATE OF t"""


BIND_EPISODES = """UPDATE episodes SET topic_ids = ARRAY(SELECT DISTINCT unnest(topic_ids || %s::text[]))
WHERE id = ANY(%s::text[])"""


_UNFILED_ENTRIES = """WHERE e.space_id IN (SELECT space_id FROM episodes WHERE id = ANY(%(episodes)s::text[]))
  AND cardinality(e.topic_ids) = 0
  AND (
    EXISTS (
      SELECT 1 FROM jsonb_array_elements(
          COALESCE(e.extra->'sources', '[]'::jsonb)) AS source
      WHERE source->>'episode_id' = ANY(%(episodes)s::text[]))
    OR e.extra->>'episode_id' = ANY(%(episodes)s::text[])
  )"""

FILE_DEFAULT_ENTRIES = f"""UPDATE project_entries e SET topic_ids = ARRAY[%(topic)s]::text[]
{_UNFILED_ENTRIES}"""

DROP_UNFILED_ENTRIES = f"""DELETE FROM project_entries e {_UNFILED_ENTRIES}
  AND e.extra->>'decision_mode' IS DISTINCT FROM 'all'"""


_DROP_DRAFTS = ", drafts = '[]'::JSONB"


def set_staged(skip: bool) -> str:
    drops_drafts = _DROP_DRAFTS if skip else ""
    return f"""UPDATE add_jobs SET update_time = %s{drops_drafts},
          topic_ids = CASE WHEN %s::text IS NULL THEN topic_ids ELSE ARRAY[%s::text] END,
          organize_result = {KEEP_PERSISTENT}
              || jsonb_build_object('staged', %s::jsonb)
    WHERE episode_id = %s"""


def finalize_episode(skip: bool) -> str:
    drops_drafts = _DROP_DRAFTS if skip else ""
    return f"""UPDATE add_jobs SET topic_ids = %s{drops_drafts},
          next_retry_time = NULL, update_time = %s,
          organize_result = {KEEP_PERSISTENT} || %s::jsonb
    WHERE episode_id = %s"""


RECEIPT_MOVED = f"""UPDATE add_jobs SET topic_ids = %s, update_time = %s
WHERE episode_id = ANY(%s::text[])
  AND stage = {int(AddStage.DONE)}"""


ADVANCE_FORMATION = """UPDATE spaces SET last_formation_time = %s
WHERE id = %s AND (last_formation_time IS NULL OR last_formation_time < %s)"""


FORMATION_HELD = """SELECT 1 FROM add_jobs WHERE episode_id=%s AND space_id=%s
AND organize_result->'formation_plan'->'attachment'->>'key'=%s
AND organize_result->'formation_run'->>'token'=%s
AND (organize_result->'formation_run'->>'until')::float8 > extract(epoch from clock_timestamp())
FOR UPDATE"""

FORMATION_RECEIPT = """UPDATE add_jobs SET organize_result = (organize_result - 'formation_plan' - 'formation_run' - 's4_hot' - 's4_overview_holder')
       || %s::jsonb WHERE episode_id = %s"""


# ---------- Add queue, segmentation and retries ----------


ADD_STEP = "add_step"


FAIL_STEP = """UPDATE add_jobs SET stage = %s, failed_stage = %s, error = %s
WHERE episode_id = %s"""


CLEAR_ENTRY_FAILURES = """UPDATE add_jobs SET organize_result = organize_result - 'entries_failed'
WHERE episode_id = %s"""


COMPLETE_ENTRY_RETRY = """UPDATE add_jobs
SET organize_result = (organize_result - 'retry') || %s::jsonb
WHERE episode_id = %s"""


RETRY_ENTRIES = """UPDATE add_jobs
SET stage = %s, attempt = 0, error = NULL, lease_token = NULL,
    lease_until = NULL,
    organize_result = (organize_result - 'retry' - 'entries_failed')
        || %s::jsonb,
    next_retry_time = clock_timestamp() + %s::interval
WHERE episode_id = %s AND stage = %s"""


SET_EPISODE_CONTENT = "UPDATE episodes SET content = %s WHERE id = %s"


MOVE_TURN_EVENTS = """WITH moved AS (
    SELECT value, ordinality FROM add_jobs
    CROSS JOIN LATERAL jsonb_array_elements(stage_events) WITH ORDINALITY
    WHERE episode_id = %s AND value->>'event' = 'turn'
      AND value->'detail'->>'turn_id' = ANY(%s::text[])
), retained AS (
    UPDATE add_jobs SET stage_events = COALESCE((
        SELECT jsonb_agg(value ORDER BY ordinality)
        FROM jsonb_array_elements(stage_events) WITH ORDINALITY
        WHERE ordinality NOT IN (SELECT ordinality FROM moved)
    ), '[]'::jsonb) WHERE episode_id = %s
)
UPDATE add_jobs SET stage_events = stage_events || COALESCE((
    SELECT jsonb_agg(value ORDER BY ordinality) FROM moved
), '[]'::jsonb) WHERE episode_id = %s"""


# ---------- Task status and metrics ----------


def open_message_count(span_count: int) -> str:
    values = ", ".join(["(%s, %s, %s, %s)"] * span_count)
    return f"""SELECT count(*) AS total FROM (
        SELECT DISTINCT m.conversation_key, m.message_seq
        FROM messages m
        JOIN spaces sp ON sp.project_id = m.project_id
        JOIN (VALUES {values}) AS span(space_id, conversation_key, seq_start, seq_end)
          ON sp.id = span.space_id
         AND m.conversation_key = span.conversation_key
         AND m.message_seq BETWEEN span.seq_start AND span.seq_end) d"""


def task_episodes(
    project_id: str | None, task_id: str, user_id: str | None
) -> tuple[str, list[Any]]:
    filters = ["j.task_ids @> ARRAY[%s]::text[]"]
    params: list[Any] = [task_id]
    if project_id is not None:
        filters.append("s.project_id = %s")
        params.append(project_id)
    if user_id is not None:
        filters.append("j.organize_result->'task_owners'->%s->>'user_id' = %s")
        params.extend([task_id, user_id])
    return (
        f"""SELECT j.episode_id AS id, j.space_id, j.stage, j.topic_ids, j.drafts, j.task_ids,
           j.update_time AS updated_at, e.create_time AS opened_at,
           statement_timestamp() AS observed_at, j.stage_events,
           j.organize_result->'close'->>'reason' AS close_reason,
           (j.organize_result->'close'->>'at')::timestamptz AS closed_at,
           (j.organize_result->'task_owners'->%s->>'accepted_at')::timestamptz
               AS accepted_at,
           j.organize_result ? 'extract' AS extracted
    FROM add_jobs j JOIN episodes e ON e.id = j.episode_id
    JOIN spaces s ON s.id = j.space_id
    WHERE {" AND ".join(filters)}
    ORDER BY e.create_time, j.episode_id""",
        [task_id, *params],
    )


# ---------- Entry recall for merging ----------


def vector_text(query_vec: list[float]) -> str:
    """A query vector as JSON text, the way retrieval sends it."""
    return json.dumps([float(x) for x in query_vec], allow_nan=False)


def _merge_candidates(schema: str, scope: str) -> str:
    return f"""FROM {schema}.project_entries
    WHERE space_id = %s AND status = 0 AND parent_decision_id IS NULL
      AND {scope}"""


def recall_text(schema: str, scope: str) -> str:
    return f"""SELECT id {_merge_candidates(schema, scope)} AND search_tsv @@ plainto_tsquery(%s, %s)
    ORDER BY ts_rank_cd(search_tsv, plainto_tsquery(%s, %s)) DESC, chat_time DESC
    LIMIT %s"""


def recall_vector(schema: str, scope: str) -> str:
    return f"""SELECT id {_merge_candidates(schema, scope)} AND embedding IS NOT NULL
    ORDER BY embedding <=> %s::vector LIMIT %s"""


def recall_anchors(schema: str, scope: str) -> str:
    return f"""SELECT id, COALESCE(extra->'anchor_keys', '[]'::jsonb) AS keys
    {_merge_candidates(schema, scope)}
      AND COALESCE(extra->'anchor_keys', '[]'::jsonb) ?| %s::text[]"""


def recall_same_topic(schema: str, scope: str) -> str:
    return f"""SELECT id {_merge_candidates(schema, scope)} AND topic_ids && %s
    ORDER BY chat_time DESC, id COLLATE "C" LIMIT %s"""


def recalled_topics(schema: str) -> str:
    return f"""SELECT id, topic_ids FROM {schema}.project_entries
    WHERE id = ANY(%s::text[])"""


def retry_experiences(schema: str) -> str:
    return f"""SELECT id, topic_ids FROM {schema}.project_entries
    WHERE space_id = %s AND entry_type = 'experience'
      AND status = 0 AND id = ANY(%s::text[])"""


# ---------- Space-wide decision recall and status updates ----------


# The disputed version can itself be archived. Its objections belong in history,
# not the next round of active candidates, even for unfiltered Space-wide recall.
_LIVE_DECISION = """(status=0 OR (status=2 AND EXISTS (
    SELECT 1 FROM project_entries parent
    WHERE parent.id=project_entries.parent_decision_id AND parent.status=0)))"""


DECISION_STATUS_GUARD = f"""SELECT count(*) FILTER (WHERE {_LIVE_DECISION}) AS eligible,
  md5(string_agg(json_build_array(id,status,parent_decision_id,version,topic_ids)::text,
                 ',' ORDER BY id)) AS fingerprint,
  array_agg(id ORDER BY id) FILTER (WHERE id=ANY(%s::text[])) AS replay
FROM project_entries WHERE space_id=%s AND entry_type='decision'
  AND ({_LIVE_DECISION} OR id=ANY(%s::text[]))"""

EXISTING_ENTRY_IDS = "SELECT id FROM project_entries WHERE space_id=%s AND id=ANY(%s::text[])"

# Include rows staged under the former per-Topic ID scheme during a rolling upgrade.
REPLAYED_DECISION_IDS = """SELECT id, extra->'joined_drafts' AS joined,
    extra->'sources'->0->>'episode_id' AS episode_id
FROM project_entries WHERE space_id=%s AND entry_type='decision'
AND (extra->'joined_drafts' ?| %s::text[] OR id=ANY(%s::text[]))"""


DECISION_TEXT_ROOTS = f"""WITH q AS (SELECT websearch_to_tsquery(%s::regconfig,%s) AS query)
SELECT COALESCE(parent_decision_id,id) AS root
FROM project_entries, q WHERE space_id=%s AND entry_type='decision'
AND {_LIVE_DECISION} AND search_tsv @@ q.query
ORDER BY ts_rank(search_tsv,q.query) DESC,chat_time DESC,id LIMIT %s"""

DECISION_VECTOR_ROOTS = f"""SELECT COALESCE(parent_decision_id,id) AS root
FROM project_entries WHERE space_id=%s AND entry_type='decision'
AND {_LIVE_DECISION} AND embedding IS NOT NULL
ORDER BY embedding <=> %s::vector, chat_time DESC,id LIMIT %s"""

DECISION_FAMILIES = """SELECT id, parent_decision_id FROM project_entries
WHERE space_id=%s AND entry_type='decision'
AND ((status=0 AND id=ANY(%s::text[])) OR
     (status=2 AND parent_decision_id=ANY(%s::text[]))) ORDER BY id"""


# Physical parents are flattened for retrieval. Each successor preserves the
# immediate edge so a queued edit can stop at the correct historical version.
DECISION_LINEAGE = """WITH RECURSIVE lineage AS (
    SELECT id,status,chat_time,parent_decision_id,extra FROM project_entries
    WHERE space_id=%s AND entry_type='decision' AND id=ANY(%s)
    UNION
    SELECT e.id,e.status,e.chat_time,e.parent_decision_id,e.extra FROM lineage l
    JOIN project_entries e ON (
        (l.status=1 AND e.id=COALESCE(l.extra->>'successor_id', l.parent_decision_id))
        OR e.id IN (SELECT value FROM jsonb_each_text(l.extra->'topic_successors')))
    WHERE e.space_id=%s AND e.entry_type='decision'
)
SELECT id, chat_time, extra->'message_seq' AS message_seq,
    extra->>'conversation_id' AS conversation_id,
    COALESCE(extra->>'successor_id',parent_decision_id) AS successor,
    extra->'topic_successors' AS topic_successors, extra->>'correction_id' AS correction_id,
    COALESCE((extra->>'item_version')::bigint,1) AS version,
    extra->>'successor_kind' AS kind FROM lineage"""

# Only delayed writes need a view of predecessor edges. Never include retired
# objections, which have the same physical parent but a different lineage.
DECISION_LINEAGES = """SELECT id, parent_decision_id, chat_time,
    extra->'message_seq' AS message_seq, extra->>'conversation_id' AS conversation_id,
    extra->'supersedes' AS predecessors, extra->>'successor_kind' AS successor_kind
FROM project_entries WHERE space_id=%s AND entry_type='decision'
AND ((status=0 AND id=ANY(%s::text[])) OR (status=1 AND parent_decision_id=ANY(%s::text[])
AND NOT (extra ? 'objection_to'))) ORDER BY id FOR UPDATE"""

SET_DECISION_LINKS = """UPDATE project_entries SET extra=extra || %s::jsonb,version=version+1,
update_time=GREATEST(clock_timestamp(),update_time + interval '1 microsecond')
WHERE space_id=%s AND id=%s AND entry_type='decision'"""

ADVANCE_DECISION_HISTORY = """UPDATE project_entries SET extra=extra || %s::jsonb,version=version+1,
update_time=clock_timestamp() WHERE space_id=%s AND id=%s
AND entry_type='decision' AND status=1"""

SPLIT_DECISION_HISTORY = """INSERT INTO project_entries
(id,space_id,topic_ids,entry_type,status,parent_decision_id,content,
 chat_time,user_ids,extra,embedding)
SELECT %s,space_id,%s,'decision',1,%s,content,chat_time,user_ids,
       (extra - 'joined_drafts' - 'topic_successors') || %s::jsonb,embedding
FROM project_entries WHERE space_id=%s AND id=%s AND status=0 AND entry_type='decision'"""

SPLIT_DECISION_MEMBERSHIP = """UPDATE project_entries SET topic_ids=%s, version=version+1,
update_time=clock_timestamp(), extra=jsonb_set(extra,'{topic_successors}',
  COALESCE(extra->'topic_successors','{}'::jsonb) || %s::jsonb)
WHERE space_id=%s AND id=%s AND entry_type='decision' AND status=0"""

# Keep the disputed text, scope and embedding when only some members withdraw.
CONTINUE_OBJECTION = """INSERT INTO project_entries
(id,space_id,topic_ids,entry_type,status,parent_decision_id,content,chat_time,user_ids,extra,embedding)
SELECT %s,space_id,topic_ids,entry_type,status,parent_decision_id,content,%s,%s,%s,embedding
FROM project_entries WHERE space_id=%s AND id=%s AND entry_type='decision' AND status=2"""

APPEND_DECISION_CONFIRMATIONS = """UPDATE project_entries SET user_ids=%s, topic_ids=%s,
extra=extra || %s::jsonb, version=version+1,
update_time=GREATEST(clock_timestamp(), update_time + interval '1 microsecond')
WHERE space_id=%s AND id=%s AND entry_type='decision' AND status IN (0,1,2)"""

REFERENCED_DECISION_HISTORY = """SELECT ref.draft,h.*
FROM jsonb_to_recordset(%s::jsonb) AS ref(
    draft text, roots text[], source text, ids text[], days text[], label text, previous boolean
) CROSS JOIN LATERAL (
    SELECT id,status,parent_decision_id,content,chat_time,user_ids,
           extra->>'subject' AS subject,extra->'sources'->0->>'quote' AS quote,
           COALESCE((extra->>'item_version')::bigint,1) AS version, score.strength
    FROM project_entries AS prior
    CROSS JOIN LATERAL (
        SELECT strpos(lower(ref.source),nullif(lower(prior.content),''))>0
            OR strpos(lower(ref.source),nullif(lower(prior.extra->'sources'->0->>'quote'),''))>0
            AS quoted
    ) evidence
    CROSS JOIN LATERAL (
        SELECT CASE
            WHEN cardinality(ref.ids)>0 THEN CASE WHEN prior.id=ANY(ref.ids) THEN 4 END
            WHEN cardinality(ref.days)>0 THEN CASE
                WHEN to_char(prior.chat_time AT TIME ZONE 'UTC','YYYY-MM-DD')=ANY(ref.days)
                  OR to_char(prior.chat_time AT TIME ZONE 'UTC','MM-DD')=ANY(ref.days)
                THEN CASE WHEN quoted THEN 3 ELSE 2 END END
            WHEN quoted THEN 2
            WHEN lower(split_part(translate(prior.content,'：',':'),':',1))=lower(ref.label) THEN 1
            WHEN ref.previous AND prior.extra->>'successor_id'=prior.parent_decision_id THEN 1
        END AS strength
    ) score
    WHERE space_id=%s AND entry_type='decision'
        AND parent_decision_id=ANY(ref.roots) AND status=1 AND score.strength IS NOT NULL
        AND NOT (extra ? 'objection_to')
        AND (extra ? 'successor_id' OR EXISTS (
            -- Older writes did not distinguish a retired rule from a settled
            -- objection. Require reciprocal, unambiguous evidence of succession.
            SELECT 1 FROM project_entries successor
            WHERE successor.space_id=prior.space_id AND successor.entry_type='decision'
              AND successor.id=prior.extra->>'status_updated_by'
              AND (successor.id=prior.parent_decision_id OR
                   (successor.status=1 AND successor.parent_decision_id=prior.parent_decision_id))
              AND successor.extra->'supersedes'=jsonb_build_array(prior.id)
        ))
    ORDER BY score.strength DESC, id LIMIT 2
) AS h ORDER BY ref.draft,h.strength DESC,h.id"""


def decision_statements(*, lock: bool) -> str:
    statement = f"""SELECT id, status, parent_decision_id, content, chat_time, user_ids, topic_ids,
           COALESCE((extra->>'item_version')::bigint,1) AS version,
           extra->'message_seq' AS message_seq, extra->>'conversation_id' AS conversation_id,
           extra->>'successor_id' AS successor_id, extra->>'successor_kind' AS successor_kind,
           extra->>'effective_time' AS effective_time,
           extra->'retained_history' AS retained_history,
           extra->'sources'->0->>'quote' AS quote,
           extra->'source'->>'quote' AS child_quote,
           extra->'sources'->0->>'author_name' AS author_name,
           extra->'sources'->0->>'author_role' AS author_role
    FROM project_entries WHERE space_id=%s AND entry_type='decision'
    AND ((%s AND {_LIVE_DECISION}) OR id=ANY(%s::text[]))"""
    if lock:
        # Lock in the same order as other Entry writers, then restore business order.
        statement = f"SELECT * FROM ({statement} ORDER BY id FOR UPDATE) AS held"
    return statement + " ORDER BY chat_time,id"


# Formation replays original drafts only. Follow retained IDs across successive
# splits, including archived intermediates, without following replacement rules.
BIND_DECISION_TOPICS = """WITH RECURSIVE lineage(id, space_id, extra) AS (
    SELECT id, space_id, extra FROM project_entries
    WHERE space_id=%s AND entry_type='decision' AND id=%s
    UNION
    SELECT child.id, child.space_id, child.extra
    FROM lineage parent
    CROSS JOIN LATERAL jsonb_array_elements_text(
        parent.extra->'partial_replacement'->'retained_ids') AS link(id)
    JOIN project_entries child ON child.id=link.id AND child.space_id=parent.space_id
        AND child.entry_type='decision' AND child.extra->>'retained_from'=parent.id
)
UPDATE project_entries SET extra=CASE WHEN cardinality(topic_ids)=0
    THEN extra || '{"staged_before_binding":true}'::jsonb ELSE extra END, topic_ids=ARRAY(
    SELECT DISTINCT unnest(topic_ids || %s::text[])), version=version+1,
    update_time=clock_timestamp()
WHERE id IN (SELECT id FROM lineage) AND NOT topic_ids @> %s::text[]"""

TOUCH_DISPUTED_DECISIONS = """UPDATE project_entries SET version=version+1,
update_time=GREATEST(clock_timestamp(), update_time + interval '1 microsecond')
WHERE space_id=%s AND entry_type='decision' AND status=0 AND id=ANY(%s::text[])"""

INSERT_DECISION = """INSERT INTO project_entries
(id,space_id,topic_ids,entry_type,status,parent_decision_id,content,chat_time,user_ids,extra,embedding)
VALUES (%s,%s,%s,'decision',%s,%s,%s,%s,%s,%s,%s::vector)"""

REPARENT_DECISION_HISTORY = """UPDATE project_entries SET parent_decision_id=%s,version=version+1,
update_time=now() WHERE space_id=%s AND parent_decision_id=%s AND status=1"""

UPDATE_DECISION_STATUS = """UPDATE project_entries SET status=%s,parent_decision_id=%s,
extra=extra || %s::jsonb,version=version+1,update_time=now()
WHERE space_id=%s AND id=%s AND entry_type='decision' AND status IN (0,2)"""

RETAINED_DECISION_PARENTS = """SELECT id, topic_ids, user_ids, chat_time, extra FROM project_entries
WHERE space_id=%s AND entry_type='decision' AND id=ANY(%s::text[])"""


# ---------- Message evidence and submitters ----------


GRANTS = """
    SELECT s.project_id, e.conversation_key, e.space_id,
           e.message_seq_start AS first_seq, e.message_seq_end AS last_seq
    FROM episodes e JOIN spaces s ON s.id = e.space_id
    WHERE (%(tenant)s::text IS NULL OR s.project_id=%(tenant)s)
      AND (%(spaces)s::text[] IS NULL OR s.id=ANY(%(spaces)s))
"""

VISIBLE = f"""EXISTS (SELECT 1 FROM ({GRANTS}) g WHERE g.project_id=m.project_id
    AND g.conversation_key=m.conversation_key
    AND m.message_seq BETWEEN g.first_seq AND g.last_seq)"""

# A row's columns, in ROW_COLUMNS order.
ROW_SELECT = ", ".join(f"m.{name}" for name in ROW_COLUMNS)


EVIDENCE_INSTALLED = """SELECT 1 FROM pg_attribute WHERE attrelid=to_regclass('messages')
AND attname='chunk_kind' AND NOT attisdropped
AND to_regclass('episodes') IS NOT NULL"""


READ_MESSAGE_FIELD = f"""SELECT {ROW_SELECT} FROM messages m
WHERE m.message_id=%(message_id)s AND m.conversation_key=%(conversation)s
  AND m.source_path=%(path)s AND {VISIBLE}
ORDER BY m.message_seq DESC, m.chunk_seq"""


TURN_STARTS = """SELECT DISTINCT ON (m.conversation_key, m.turn_seq)
        m.conversation_key, m.turn_seq, m.message_id
 FROM messages m
 WHERE m.project_id = ANY(%(projects)s)
   AND m.conversation_key = ANY(%(conversations)s)
   AND m.turn_seq = ANY(%(turns)s)
 ORDER BY m.conversation_key, m.turn_seq, m.message_seq, m.chunk_seq"""


GREP_MESSAGES = f"""WITH matched AS (
    SELECT DISTINCT m.project_id, m.conversation_key, m.message_seq
    FROM messages m
    WHERE (%(conversation)s::text IS NULL OR m.conversation_key=%(conversation)s)
      AND (%(role)s::text IS NULL OR m.role=%(role)s)
      AND (%(tool)s::text IS NULL OR m.tool_name=%(tool)s)
      AND (%(after_conversation)s::text IS NULL
           OR (m.conversation_key COLLATE "C",m.message_seq)
              >= (%(after_conversation)s,%(after_seq)s))
      AND m.content ~ %(regex)s
      AND {VISIBLE})
SELECT {ROW_SELECT} FROM messages m
JOIN matched u USING (project_id, conversation_key, message_seq)
ORDER BY m.conversation_key COLLATE "C", m.message_seq, m.chunk_seq"""


EVIDENCE_SUBMITTERS = """SELECT r.pos, m.message_seq, m.task_id, j.organize_result->'task_ranges' AS ranges,
       j.organize_result->'task_owners' AS owners,
       CASE WHEN cardinality(j.task_ids) = 1 THEN j.user_id END AS sole_submitter
FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[]) WITH ORDINALITY
     AS r(space_id, episode_id, conversation_id, message_id, pos)
JOIN episodes e ON e.space_id = r.space_id
    AND (r.episode_id IS NULL OR r.episode_id = e.id)
    AND (r.conversation_id IS NULL OR r.conversation_id = e.conversation_key)
JOIN add_jobs j ON j.episode_id = e.id
JOIN spaces s ON s.id = e.space_id
JOIN messages m ON m.project_id = s.project_id
    AND m.conversation_key = e.conversation_key AND m.message_id = r.message_id
    AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end"""


# ---------- Entry writes, decision children and lane savepoints ----------


ENTRY_TEMPLATE = "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::vector, %s, %s)"


def insert_entries(schema: str, *, skip_existing: bool) -> str:
    statement = f"""INSERT INTO {schema}.project_entries (id, topic_ids, space_id, entry_type,
        status, parent_decision_id, content, chat_time, user_ids, extra, embedding,
        create_time, update_time) VALUES %s"""
    return statement + " ON CONFLICT (id) DO NOTHING" if skip_existing else statement


def child_statuses(schema: str) -> str:
    return f"SELECT id, status FROM {schema}.project_entries WHERE parent_decision_id = %s"


def delete_conflicts(schema: str) -> str:
    return f"""DELETE FROM {schema}.project_entries
    WHERE parent_decision_id = %s AND status = %s AND NOT (id = ANY(%s))"""


def resolve_conflict(schema: str) -> str:
    return f"""UPDATE {schema}.project_entries
    SET status = %s, extra = extra || %s::jsonb, version = version + 1,
        update_time = %s
    WHERE id = %s AND status = %s"""


def update_conflict(schema: str) -> str:
    return f"""UPDATE {schema}.project_entries SET content = %s, chat_time = %s,
        user_ids = %s, extra = %s::jsonb, embedding = %s::vector,
        version = version + 1, update_time = %s
    WHERE id = %s"""


def overwrite_entry(schema: str) -> str:
    return f"""UPDATE {schema}.project_entries SET content = %s, chat_time = %s, user_ids = %s,
        extra = %s::jsonb, embedding = %s::vector, status = %s, version = version + 1,
        update_time = %s
    WHERE id = %s AND %s = ANY(topic_ids) AND status = ANY(%s) AND entry_type = %s
      AND parent_decision_id IS NULL"""


def lock_entries(schema: str) -> str:
    return f"""SELECT id, topic_ids, version FROM {schema}.project_entries
    WHERE id = ANY(%s) AND parent_decision_id IS NULL ORDER BY id FOR UPDATE"""


def delete_entries(schema: str, *, by_type: bool = False) -> str:
    return f"""DELETE FROM {schema}.project_entries
    WHERE %s = ANY(topic_ids) AND id = ANY(%s) AND status = %s""" + (
        " AND entry_type = %s" if by_type else ""
    )


# ---------- Topic writes, removal and rank signals ----------


def create_topic(schema: str) -> str:
    return f"""INSERT INTO {schema}.topics (id, space_id, topic_name, topic_summary,
        topic_description, sources, conversation_ids, embedding, anchors, anchor_keys,
        first_chat_time, last_chat_time, create_time, update_time, commit_time)
    VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::text[], %s::vector, %s::jsonb,
            %s::text[], %s, %s, %s, %s, %s)"""


def update_topic(schema: str) -> str:
    return f"""UPDATE {schema}.topics SET
        topic_summary = COALESCE(%s, topic_summary),
        topic_description = COALESCE(%s, topic_description),
        embedding = CASE WHEN %s THEN %s::vector ELSE embedding END,
        anchors = COALESCE(%s::jsonb, anchors),
        anchor_keys = COALESCE(%s::text[], anchor_keys),
        sources = %s::jsonb,
        conversation_ids = %s::text[],
        last_chat_time = COALESCE(%s, last_chat_time),
        update_time = %s,
        commit_time = %s,
        version = version + 1
    WHERE id = %s AND space_id = %s AND version = %s"""


def merge_topic_header(schema: str) -> str:
    return f"""UPDATE {schema}.topics SET
        version = version + CASE
            WHEN %s::text IS DISTINCT FROM topic_summary AND %s::text IS NOT NULL
              OR %s::text IS DISTINCT FROM topic_description AND %s::text IS NOT NULL
            THEN 1 ELSE 0 END,
        topic_summary = COALESCE(%s, topic_summary),
        topic_description = COALESCE(%s, topic_description),
        embedding = CASE WHEN %s THEN %s::vector ELSE embedding END,
        anchors = %s::jsonb,
        anchor_keys = %s::text[],
        sources = %s::jsonb,
        conversation_ids = %s::text[],
        last_chat_time = GREATEST(last_chat_time, COALESCE(%s, last_chat_time)),
        update_time = %s,
        commit_time = %s
    WHERE id = %s AND space_id = %s"""


def sync_child_topics(schema: str) -> str:
    return f"""UPDATE {schema}.project_entries c SET topic_ids = p.topic_ids
    FROM {schema}.project_entries p
    WHERE c.parent_decision_id = p.id AND c.topic_ids && %s::text[]"""


def delete_orphans(schema: str) -> str:
    return f"""DELETE FROM {schema}.project_entries
    WHERE cardinality(topic_ids) > 0 AND topic_ids <@ %s::text[]"""


def unlink_topics(schema: str, table: str) -> str:
    return f"""UPDATE {schema}.{table}
    SET topic_ids = ARRAY(SELECT x FROM unnest(topic_ids) AS x WHERE x <> ALL(%s::text[]))
    WHERE topic_ids && %s::text[]"""


def space_clear_time(schema: str) -> str:
    return f"SELECT clear_time FROM {schema}.spaces WHERE id = %s FOR KEY SHARE"


def lock_topics(schema: str) -> str:
    return f"""SELECT id, sources, anchors FROM {schema}.topics WHERE id = ANY(%s)
    AND space_id = %s ORDER BY id FOR NO KEY UPDATE"""


def rank_signals(schema: str) -> str:
    return f"""
    SELECT t.id, t.last_chat_time,
        (SELECT count(*) FROM {schema}.project_entries e
            WHERE t.id = ANY(e.topic_ids) AND e.status = 2 AND EXISTS (
                SELECT 1 FROM {schema}.project_entries p
                WHERE p.id=e.parent_decision_id AND p.status=0)),
        (SELECT count(*) FROM {schema}.project_entries e
            WHERE t.id = ANY(e.topic_ids) AND e.entry_type = 'decision' AND e.status = 0),
        (SELECT count(*) FROM {schema}.project_entries e
            WHERE t.id = ANY(e.topic_ids) AND e.entry_type = 'experience' AND e.status = 0
              AND e.extra->>'exp_status' = 'verified'),
        (SELECT count(DISTINCT m.u) FROM (
            SELECT unnest(e.user_ids) AS u FROM {schema}.project_entries e
                WHERE t.id = ANY(e.topic_ids) AND e.status = 0
            UNION ALL
            SELECT jsonb_array_elements_text(CASE jsonb_typeof(COALESCE(s->'user_ids', s->'user_id'))
                    WHEN 'array' THEN COALESCE(s->'user_ids', s->'user_id')
                    WHEN 'string' THEN jsonb_build_array(COALESCE(s->'user_ids', s->'user_id'))
                    ELSE '[]'::jsonb END)
                FROM jsonb_array_elements(t.sources) s) m
            WHERE m.u <> ''),
        cardinality(t.conversation_ids)
    FROM {schema}.topics t WHERE t.id = ANY(%s)"""


def set_topic_ranks(schema: str) -> str:
    return f"""UPDATE {schema}.topics t
    SET extra = t.extra || jsonb_build_object('rank_time', v.rank_time,
                                              'rank', v.rank::jsonb)
    FROM (VALUES %s) AS v(id, rank_time, rank) WHERE t.id = v.id"""


# ---------- Spaces and access gates ----------


_SPACE_BASE = (
    "id",
    "project_id",
    "space_name",
    "instructions",
    "create_time",
    "update_time",
    "clear_time",
)
# Only get_space loads Add state.
_SPACE_ADD = ("resource_bindings", "last_formation_time", "formation_version")
SPACE_FIELDS = _SPACE_BASE + _SPACE_ADD
_SPACE_COLS = ", ".join(_SPACE_BASE)
_SPACE_ADD_COLS = ", ".join(_SPACE_ADD)


def update_space(
    schema: str, space_id: str, space_name: str | None, instructions: str | None
) -> tuple[str, list[str | None]]:
    sets = ["update_time = now()"]
    params: list[str | None] = []
    if space_name is not None:
        sets.append("space_name = %s")
        params.append(space_name)
    if instructions is not None:
        sets.append("instructions = %s")
        params.append(instructions or None)
    return f"UPDATE {schema}.spaces SET {', '.join(sets)} WHERE id = %s", [*params, space_id]


def create_space(schema: str) -> str:
    return f"""INSERT INTO {schema}.spaces (id, project_id, space_name, instructions)
    VALUES (%s, %s, %s, %s) RETURNING {_SPACE_COLS}"""


def search_spaces(schema: str) -> str:
    """Unfiled entries count. A message or turn requires a covering Episode."""
    return f"""SELECT s.id, s.project_id,
            (EXISTS (SELECT 1 FROM {schema}.topics t WHERE t.space_id = s.id)
             OR EXISTS (SELECT 1 FROM {schema}.project_entries e WHERE e.space_id = s.id)
             OR EXISTS (SELECT 1 FROM {schema}.episodes ep WHERE ep.space_id = s.id))
        FROM {schema}.spaces s WHERE s.id = ANY(%s)"""


def spaces_by_id(schema: str) -> str:
    return f"SELECT {_SPACE_COLS} FROM {schema}.spaces WHERE id = ANY(%s)"


def delete_space(schema: str) -> str:
    return f"DELETE FROM {schema}.spaces WHERE id = %s"


def get_space(schema: str) -> str:
    return f"SELECT {_SPACE_COLS}, {_SPACE_ADD_COLS} FROM {schema}.spaces WHERE id = %s"


def clear_space(schema: str) -> str:
    return f"""UPDATE {schema}.spaces SET clear_time = clock_timestamp(),
        last_formation_time = NULL, formation_version = formation_version + 1
    WHERE id = %s"""


def delete_space_entries(schema: str) -> str:
    return f"DELETE FROM {schema}.project_entries WHERE space_id = %s"


def delete_space_topics(schema: str) -> str:
    return f"DELETE FROM {schema}.topics WHERE space_id = %s"


def delete_space_episodes(schema: str) -> str:
    return f"DELETE FROM {schema}.episodes WHERE space_id = %s"


def lock_space(schema: str, *, exclusive: bool) -> str:
    mode = "UPDATE" if exclusive else "KEY SHARE"
    return f"SELECT 1 FROM {schema}.spaces WHERE id = %s FOR {mode}"


def lock_space_jobs(schema: str) -> str:
    return f"""SELECT j.episode_id FROM {schema}.episodes e
    JOIN {schema}.add_jobs j ON j.episode_id = e.id
    WHERE e.space_id = %s ORDER BY j.episode_id FOR UPDATE OF j"""


# ---------- Topic and entry pages, detail and decision updates ----------


def _page(columns: str, source: str, order: str, params: list[Any]) -> tuple[str, str, list[Any]]:
    """The count and page must use the same scope and filters."""
    return (
        f"SELECT count(*) FROM {source}",
        f"SELECT {columns} FROM {source} ORDER BY {order} LIMIT %s OFFSET %s",
        params,
    )


def topic_page(
    schema: str, space_id: str, filters: list[TopicFilter] | None, *, published_only: bool
) -> tuple[str, str, list[Any]]:
    params: list[Any] = [space_id]
    where = SPACE_TOPICS + filters_sql(filters, params, TOPIC_TIME_COLUMNS)
    if published_only:
        # A proposed Topic is published only once S4 writes its entries.
        where += " AND t.extra->>'committed_at' IS NOT NULL"
    return _page(_TOPIC_COLS, f"{schema}.topics t WHERE {where}", TOPIC_ORDER, params)


def entry_page(
    schema: str, topic_id: str, entry_type: str, filters: list[TopicFilter] | None
) -> tuple[str, str, list[Any]]:
    params: list[Any] = [topic_id, entry_type, int(EntryStatus.ACTIVE)]
    where = "%s = ANY(e.topic_ids) AND e.entry_type = %s AND e.status = %s"
    if entry_type == "timeline":
        where += " AND " + _visible_progress(schema)
    where += filters_sql(filters, params, ENTRY_TIME_COLUMNS)
    return _page(
        _public_entry(schema), f"{schema}.project_entries e WHERE {where}", RECENT_ORDER, params
    )


def preview_entries(schema: str) -> str:
    # Scope both the preview and its timeline deduplication to the requested space.
    return f"""SELECT {_public_entry(schema)} FROM (
        SELECT e.*, owned.topic_id AS owner_topic_id,
               row_number() OVER (
                   PARTITION BY owned.topic_id, e.entry_type
                   ORDER BY {RECENT_ORDER}
               ) AS rn
        FROM {schema}.project_entries e
        CROSS JOIN LATERAL unnest(e.topic_ids) AS owned(topic_id)
        WHERE e.space_id = %s AND owned.topic_id = ANY(%s) AND e.status = %s
          AND {_visible_progress(schema)}) e
    WHERE e.rn <= %s
    ORDER BY e.owner_topic_id, e.entry_type, e.rn"""


def topics_by_id(schema: str) -> str:
    return f"""SELECT {_TOPIC_COLS} FROM {schema}.topics t
    WHERE t.id = ANY(%s) AND NOT {_PENDING}"""


def topic_entries(schema: str) -> str:
    return f"""SELECT {_public_entry(schema)} FROM {schema}.project_entries e
    WHERE e.topic_ids && %s AND e.status = %s AND {_visible_progress(schema)}
    ORDER BY {CHRONOLOGICAL_ORDER}"""


def _entry_in_scope(schema: str, alias: str, *, has_public: str | None = None) -> str:
    # Earlier Space clears could leave rows with no Topic. Check storage time,
    # since a later Add may legitimately replay a message from before the clear.
    has_public = has_public or f"cardinality({_public_ids(schema, alias)})>0"
    return f"""(cardinality({alias}.topic_ids)=0 OR {has_public}
             OR {alias}.extra->>'staged_before_binding'='true')
        AND (cardinality({alias}.topic_ids) > 0 OR NOT EXISTS (
        SELECT 1 FROM {schema}.spaces s WHERE s.id = {alias}.space_id
          AND s.clear_time >= {alias}.create_time))"""


def _entry_visible(schema: str, alias: str) -> str:
    return f"{_visible_progress(schema, alias)} AND {_entry_in_scope(schema, alias)}"


def _decision_root(schema: str, alias: str, *, detail: bool = False) -> str:
    """Historical objections resolve to the current owner. Only search groups live ones."""
    parent = f"{alias}.parent_decision_id"
    if detail:
        parent = f"CASE WHEN {alias}.status={int(EntryStatus.ARCHIVED)} THEN {parent} END"
    return f"""COALESCE(CASE WHEN {alias}.status={int(EntryStatus.CONFLICT)} THEN (
        SELECT p.parent_decision_id FROM {schema}.project_entries p
        WHERE p.id={alias}.parent_decision_id AND p.space_id={alias}.space_id
    ) END, {parent}, {alias}.id)"""


def get_entry(schema: str) -> str:
    return f"""SELECT {_public_entry(schema)} FROM {schema}.project_entries e
    WHERE e.id = (SELECT {_decision_root(schema, "c", detail=True)}
                  FROM {schema}.project_entries c
                  WHERE c.id = %s
                    AND (c.status = %s OR c.parent_decision_id IS NOT NULL))
      AND {_entry_visible(schema, "e")}
      AND (e.parent_decision_id IS NULL OR EXISTS (
          SELECT 1 FROM {schema}.project_entries p
          WHERE p.id = e.parent_decision_id AND p.space_id = e.space_id
            AND p.entry_type = 'decision' AND p.status = {int(EntryStatus.ACTIVE)}
            AND {_entry_visible(schema, "p")}))"""


def get_merged_decision(schema: str) -> str:
    return f"""SELECT {_public_entry(schema)} FROM {schema}.project_entries e
    WHERE e.entry_type = 'decision' AND e.status = %s
      AND e.extra->'merged_decision_ids' ? %s
      AND {_entry_visible(schema, "e")}
    ORDER BY e.id LIMIT 1"""


def decision_topic_ids(schema: str) -> str:
    return f"""SELECT e.space_id, e.topic_ids FROM {schema}.project_entries e
    JOIN {schema}.spaces s ON s.id = e.space_id
    WHERE e.id = %s AND e.entry_type = 'decision' AND e.status = %s AND e.update_time = %s
    FOR KEY SHARE OF s"""


def lock_rank_topics(schema: str) -> str:
    return f"""SELECT id FROM {schema}.topics
    WHERE space_id = %s AND id = ANY(%s) ORDER BY id FOR NO KEY UPDATE"""


def update_decision(schema: str) -> str:
    return f"""WITH updated AS (
        UPDATE {schema}.project_entries SET content = %s,
            embedding = %s::vector, version = version + 1,
            extra = jsonb_set(extra,'{{item_version}}',
                to_jsonb(COALESCE((extra->>'item_version')::bigint,1)+1)),
            update_time = clock_timestamp()
        WHERE id = %s AND entry_type = 'decision' AND status = %s
          AND update_time = %s
        RETURNING id, topic_ids),
    conflicts AS (
        DELETE FROM {schema}.project_entries c USING updated
        WHERE c.parent_decision_id = updated.id AND c.status = %s)
    SELECT topic_ids FROM updated"""


def lock_removal_spaces(schema: str, *, exclusive: bool) -> str:
    mode = "UPDATE" if exclusive else "KEY SHARE"
    return f"""SELECT id FROM {schema}.spaces
    WHERE id IN (SELECT space_id FROM {schema}.topics WHERE id = ANY(%s))
    ORDER BY id FOR {mode}"""


def removal_jobs(schema: str, *, lock: bool) -> str:
    # A Formation owner can be outside the Episodes assigned to a removed Topic.
    return f"""SELECT j.episode_id FROM {schema}.add_jobs j
    WHERE j.episode_id IN (
        SELECT id FROM {schema}.episodes
        WHERE space_id = ANY(%(spaces)s) AND topic_ids && %(topics)s::text[]
        UNION ALL
        SELECT episode_id FROM {schema}.add_jobs
        WHERE space_id = ANY(%(spaces)s) AND organize_result ? 'formation_plan'
          AND EXISTS (
            SELECT 1 FROM jsonb_array_elements(
                organize_result->'formation_plan'->'assignments') a
            WHERE a->'topic'->>'id' = ANY(%(topics)s))
    ) ORDER BY j.episode_id {"FOR UPDATE OF j" if lock else ""}"""


def lock_removal_topics(schema: str) -> str:
    return f"""SELECT id, space_id FROM {schema}.topics
    WHERE space_id = ANY(%(spaces)s) AND id = ANY(%(topics)s) ORDER BY id FOR UPDATE"""


def lock_removal_entries(schema: str) -> str:
    # Include children affected by ON DELETE CASCADE even if their own arrays differ.
    return f"""WITH affected AS (
        SELECT id FROM {schema}.project_entries WHERE topic_ids && %s::text[]
    ) SELECT id FROM {schema}.project_entries
    WHERE id IN (
        SELECT id FROM affected
        UNION ALL
        SELECT c.id FROM {schema}.project_entries c JOIN affected p ON p.id=c.parent_decision_id
    ) ORDER BY id FOR UPDATE"""


def lock_removal_episodes(schema: str) -> str:
    return f"""SELECT id FROM {schema}.episodes WHERE topic_ids && %s::text[]
    ORDER BY id FOR NO KEY UPDATE"""


def delete_topics(schema: str) -> str:
    return f"DELETE FROM {schema}.topics WHERE id = ANY(%s)"


# ---------- Full-text and vector search ----------


def entry_similarities(*, grouped: bool = False) -> str:
    """Compare only candidates competing for the same slots within a Space."""
    candidates = """WITH candidates AS MATERIALIZED (
        SELECT id, space_id, embedding FROM project_entries
        WHERE space_id = ANY(%s) AND id = ANY(%s)
          AND status = 0 AND embedding IS NOT NULL
    )"""
    score = "SELECT a.id AS lhs, b.id AS rhs, 1 - (a.embedding <=> b.embedding) AS cosine"
    if not grouped:
        return f"""{candidates}
        {score} FROM candidates a JOIN candidates b ON a.space_id = b.space_id AND a.id < b.id"""
    # Form unique pairs before touching vectors. An entry may compete in several Topics.
    return f"""{candidates}, members AS (
        SELECT * FROM unnest(%s::int[], %s::text[]) AS m(bucket, id)
    ), pairs AS (
        SELECT DISTINCT x.id AS lhs, y.id AS rhs FROM members x
        JOIN members y ON x.bucket = y.bucket AND x.id < y.id
    )
    {score} FROM pairs p JOIN candidates a ON a.id = p.lhs
    JOIN candidates b ON b.id = p.rhs AND b.space_id = a.space_id"""


_EPISODE_FIELDS = ("id", "space_id", "conversation_key", "message_seq_start", "message_seq_end",
                   "previous_episode_id", "topic_ids", "episode_summary", "content",
                   "first_chat_time", "last_chat_time", "create_time")  # fmt: skip
_EPISODE_COLS = ", ".join(f"e.{name}" for name in _EPISODE_FIELDS)


# Any query term matches: plainto_tsquery ANDs the terms, so turn & into |.
# Parameters: the text search configuration, the query text.
_ANY_TERMS = "replace(plainto_tsquery(%s::regconfig, %s)::text, ' & ', ' | ')::tsquery"


_QUERY_TERMS = f" CROSS JOIN (SELECT {_ANY_TERMS}) AS q(value)"


EXPORT_SNAPSHOT = "SELECT pg_export_snapshot()"
IMPORT_SNAPSHOT = "SET TRANSACTION SNAPSHOT %s"


def _ranking(alias: str, query: str | list[float]) -> tuple[str, str, str, str]:
    """Measure, join, predicate and order for one ranked table."""
    if isinstance(query, str):
        return (
            f"ts_rank_cd({alias}.search_tsv, q.value)",
            _QUERY_TERMS,
            f"{alias}.search_tsv @@ q.value",
            "DESC",
        )
    return f"{alias}.embedding <=> %s::vector", "", f"{alias}.embedding IS NOT NULL", "ASC"


_QUERY_VECTOR = TypeAdapter(list[FiniteFloat])


def _query_vector(query: list[float]) -> str:
    # Validate first so nonfinite values cannot turn into JSON nulls.
    return _QUERY_VECTOR.dump_json(_QUERY_VECTOR.validate_python(query)).decode()


def _search_params(schema: str, query: str | list[float], *projection: Any) -> list[Any]:
    # The vector is bound in SELECT, text in the JOIN after any other projected values.
    if isinstance(query, str):
        return [*projection, f"{schema}.zh", query]
    return [_query_vector(query), *projection]


def search_topics(
    schema: str,
    space_ids: list[str],
    query: str | list[float],
    filters: list[TopicFilter] | None,
    top_k: int,
    conversation_id: str | None,
) -> tuple[str, list[Any]]:
    measure, terms, match, order = _ranking("t", query)
    params = _search_params(schema, query, conversation_id)
    params.append(list(space_ids))
    where = "t.space_id = ANY(%s)" + filters_sql(filters, params, TOPIC_TIME_COLUMNS)
    # Keep descriptions, source lists and other wide columns out of the top-k sort.
    ranking = f"ORDER BY measure {order}, in_conversation DESC NULLS LAST, t.id, t.space_id"
    statement = f"""WITH winners AS (
        SELECT t.id, {measure} AS measure, %s = ANY(t.conversation_ids) AS in_conversation
        FROM {schema}.topics t{terms}
        WHERE {where} AND {match} AND NOT {_PENDING}
        {ranking} LIMIT %s
    )
    SELECT {_TOPIC_COLS}, w.measure, w.in_conversation
    FROM winners w JOIN {schema}.topics t ON t.id = w.id
    {ranking}"""
    return statement, [*params, top_k]


def _hidden_progress(schema: str, *, fulltext: bool) -> str:
    # Only matching reports need a visibility check. Keep ALL their original
    # memberships and peers, including Decisions that don't match the query.
    filed = "m.member IS NOT NULL"
    if fulltext:
        filed = """m.member IN (SELECT unnest(topic_ids) FROM matched
                                WHERE report_id IS NOT NULL)"""
    statement = _progress_statement("p", strip_spaces=fulltext)
    # Unfiled rows only share a group when their Episode IDs compare equal.
    return f"""
            WITH peers AS NOT MATERIALIZED (
                SELECT * FROM {schema}.project_entries
                WHERE space_id = ANY(%s) AND status = {int(EntryStatus.ACTIVE)}
                  AND (entry_type = 'decision' OR (entry_type = 'timeline'
                       AND NULLIF(extra->>'derived_from', '') IS NULL))
            ), progress AS (
                SELECT p.id, p.space_id, m.member, p.entry_type, p.chat_time,
                    {statement} AS statement, p.extra->>'episode_id' AS episode,
                    p.extra->'source_refs' AS refs,
                    CASE WHEN m.member IS NULL THEN p.extra->>'episode_id' END AS unfiled_episode
                FROM peers p
                LEFT JOIN LATERAL unnest(p.topic_ids) AS m(member) ON true
                WHERE {filed} OR
                      (cardinality(p.topic_ids) = 0 AND p.extra->>'episode_id' IS NOT NULL)
            ), {_rank_progress(include_unfiled=True)}
            SELECT id FROM hidden"""


def search_entries(
    schema: str,
    space_ids: list[str],
    query: str | list[float],
    filters: list[TopicFilter] | None,
    top_k: int | None,
    per_topic: int,
    topic_ids: list[str] | None,
    entry_types: list[str] | None,
    conversation_id: str | None,
    *,
    candidates_only: bool = False,
    per_unfiled_space: int | None = None,
) -> tuple[str, list[Any]]:
    measure, terms, condition, order = _ranking("x", query)
    params = _search_params(schema, query)
    params.append(list(space_ids))
    joins, where = "", "x.space_id = ANY(%s)"
    # The lateral join already computed public memberships. A null ordinal is
    # the synthetic LEFT JOIN row, not a real (possibly legacy NULL) member.
    where += " AND " + _entry_in_scope(schema, "x", has_public="owned.ord IS NOT NULL")
    timelines = entry_types is None or "timeline" in entry_types
    share_matches = timelines and isinstance(query, str)
    report_fields = ""
    if timelines:
        visible = "NULLIF(x.extra->>'derived_from', '') IS NULL"
        if share_matches:
            # Carry the original membership array once, even for a report
            # ranked under several public Topics or a staged row without one.
            report_fields = """, CASE WHEN owned.ord = 1 OR owned.ord IS NULL
                                      THEN x.topic_ids END AS topic_ids,
                CASE WHEN x.entry_type = 'timeline' THEN x.id END AS report_id"""
        else:
            visible += f" AND x.id NOT IN ({_hidden_progress(schema, fulltext=False)})"
            params.append(list(space_ids))
        where += f" AND (x.entry_type <> 'timeline' OR ({visible}))"
    if filters:
        # A history or conflict hit is filtered on its parent decision.
        joins = f" JOIN {schema}.project_entries e ON e.id = {_decision_root(schema, 'x')}"
        where += filters_sql(filters, params, ENTRY_TIME_COLUMNS)
    if topic_ids is not None:
        # An entry may belong to several Topics: any of the requested ones qualifies.
        where += f" AND {_public_ids(schema, 'x')} && %s"
        params.append(list(topic_ids))
    if entry_types is not None:
        where += " AND x.entry_type = ANY(%s)"
        params.append(list(entry_types))
    # One row per (entry, Topic it belongs to), so an entry filed under two Topics is ranked
    # in both and a Topic's per_topic budget counts it as its own. An entry not filed into
    # any Topic yet (a staged Episode's commit) ranks under one synthetic key per Space.
    kind = ", x.entry_type" if candidates_only else ""
    metadata = ", ranked.space_id, ranked.entry_type" if candidates_only else ""
    matches = f"""SELECT {_decision_root(schema, "x")} AS id, x.space_id,
            COALESCE(owned.topic_id, 'unfiled:' || x.space_id) AS topic_id,
            CASE WHEN x.entry_type = 'timeline' THEN x.chat_time END AS report_time,
            {_timeline_position("x")} AS source_position,
            {measure} AS measure{kind}{report_fields}
        FROM {schema}.project_entries x
        LEFT JOIN LATERAL unnest({_public_ids(schema, "x")})
            WITH ORDINALITY AS owned(topic_id, ord) ON true{joins}{terms}
        WHERE (x.status = {int(EntryStatus.ACTIVE)} OR x.parent_decision_id IS NOT NULL)
          AND {where} AND {condition}"""

    if share_matches:
        # Reuse the same @@ results for Timeline visibility. Keep payloads and
        # search vectors out of the shared rows, and deduplicate before LIMIT.
        matches = f"""WITH matched AS MATERIALIZED ({matches})
            SELECT id, space_id, topic_id, report_time, source_position, measure{", entry_type" if candidates_only else ""}
            FROM matched WHERE report_id IS NULL
               OR report_id NOT IN ({_hidden_progress(schema, fulltext=True)})"""
        params.append(list(space_ids))
    best = f"""SELECT DISTINCT ON (topic_id, id) * FROM ({matches}) matches
        ORDER BY topic_id, id, measure {order}"""
    # Same tie-break as the topic stage, also without a conversation: NULL = ANY(ids) is
    # FALSE for a topic without conversations and NULL otherwise, so those topics come first.
    current = "(%s = ANY(t.conversation_ids)) DESC NULLS LAST"
    # Preserve relevance. At the per-topic cutoff, prefer recent progress among
    # equal scores, and use source position when a report contains multiple changes.
    ties = "report_time DESC NULLS LAST, source_position NULLS FIRST"
    # Retain a constant upper bound so PostgreSQL can stop row_number() early
    # in each partition. Apply the narrower bucket limit before the global LIMIT.
    cutoff = "position <= %s"
    if per_unfiled_space is None or per_unfiled_space == per_topic:
        params.append(per_topic)
    else:
        cutoff += """ AND position <= CASE WHEN ranked.topic_id = 'unfiled:' || ranked.space_id
                          THEN %s ELSE %s END"""
        params.extend([max(per_topic, per_unfiled_space), per_unfiled_space, per_topic])
    statement = f"""SELECT ranked.topic_id, ranked.id, ranked.measure{metadata} FROM (
            SELECT scored.*, row_number() OVER (
                PARTITION BY topic_id ORDER BY measure {order}, {ties}, id) AS position
            FROM ({best}) scored) ranked
        LEFT JOIN {schema}.topics t ON t.id = ranked.topic_id
        WHERE {cutoff}
        ORDER BY measure {order}, {current}, {ties}, ranked.id, ranked.space_id LIMIT %s"""
    return statement, [*params, conversation_id, top_k]


def visible_episodes(
    space_ids: list[str] | None, conversation_key: str | None = None, *, message: bool = False
) -> tuple[str, list[Any]]:
    """Conditions on an Episode `e` joined with its space `s`."""
    where = "TRUE"
    params: list[Any] = []
    if space_ids is not None:
        where += " AND e.space_id = ANY(%s)"
        params.append(list(space_ids))
    if conversation_key is not None:
        alias = "m" if message else "e"
        where += f" AND {alias}.conversation_key = %s"
        params.append(conversation_key)
    return where, params


def search_episodes(
    schema: str,
    space_ids: list[str] | None,
    query: str | list[float],
    top_k: int,
    filters: list[TopicFilter] | None,
) -> tuple[str, list[Any]]:
    measure, terms, match, order = _ranking("e", query)
    visible, params = visible_episodes(space_ids)
    time_clause = filters_sql(
        filters,
        params,
        {
            "create_time": "e.create_time",
            "update_time": "GREATEST(e.create_time, e.last_chat_time)",
        },
    )
    statement = f"""SELECT {_EPISODE_COLS}, {measure} AS measure
    FROM {schema}.episodes e
    JOIN {schema}.spaces s ON s.id = e.space_id{terms}
    WHERE e.episode_summary <> '' AND {match} AND {visible}{time_clause}
    ORDER BY measure {order}, e.id, e.space_id LIMIT %s"""
    return statement, [*_search_params(schema, query), *params, top_k]


# ---------- Message and Turn search, visible through Episode ranges ----------


# A message or Turn is read through the first Episode visible in the given spaces, ordered
# by space id and Episode id. clear_space deletes a space's Episodes, so no
# Episode from before a clear is left to hide.
def covering_episode(schema: str, space_ids: list[str] | None) -> tuple[str, list[Any]]:
    """LATERAL join on `e`: the first visible Episode of the same project and conversation
    whose message range covers row `m` (its message_seq)."""
    visible, params = visible_episodes(space_ids)
    return (
        f"""JOIN LATERAL (
            SELECT e.id, e.space_id, e.topic_ids
            FROM {schema}.episodes e JOIN {schema}.spaces s ON s.id = e.space_id
            WHERE s.project_id = m.project_id
              AND e.conversation_key = m.conversation_key
              AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
              AND {visible}
            ORDER BY e.space_id, e.id LIMIT 1) e ON true""",
        params,
    )


def search_messages(schema: str, covering: str) -> str:
    return f"""WITH hit AS (
        SELECT m.project_id, m.conversation_key, m.message_seq, m.message_id,
               e.space_id, e.id AS episode_id, e.topic_ids,
               max(ts_rank_cd(m.search_tsv, q.value)) AS measure
        FROM {schema}.messages m
        {_QUERY_TERMS}
        {covering}
        WHERE m.search_tsv @@ q.value
        GROUP BY 1, 2, 3, 4, 5, 6, 7
        ORDER BY measure DESC, m.message_id, e.space_id, m.conversation_key
        LIMIT %s)
    SELECT {MESSAGE_COLS}, hit.space_id, hit.episode_id, hit.topic_ids, hit.measure
    FROM hit JOIN {schema}.messages m
      ON (m.project_id, m.conversation_key, m.message_seq) =
         (hit.project_id, hit.conversation_key, hit.message_seq)
    ORDER BY hit.measure DESC, hit.message_id, hit.space_id,
             hit.conversation_key, m.chunk_seq"""


def messages_by_ids(schema: str, visible: str) -> str:
    return f"""SELECT {MESSAGE_COLS}, e.space_id, e.id, e.topic_ids, hit.n
    FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY
        AS hit(episode_id, message_id, n)
    JOIN {schema}.episodes e ON e.id = hit.episode_id
    JOIN {schema}.spaces s ON s.id = e.space_id
    JOIN {schema}.messages m ON m.project_id = s.project_id
        AND m.conversation_key = e.conversation_key
        AND m.message_id = hit.message_id
        AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
    WHERE {visible}
    ORDER BY hit.n, m.message_seq, m.chunk_seq"""


def find_message(schema: str, visible: str) -> str:
    return f"""WITH hit AS (
        SELECT DISTINCT ON (e.space_id, m.conversation_key)
               m.project_id, m.conversation_key, m.message_seq,
               e.space_id, e.id AS episode_id, e.topic_ids
        FROM {schema}.messages m
        JOIN {schema}.episodes e
            ON e.conversation_key = m.conversation_key
            AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
        JOIN {schema}.spaces s
            ON s.id = e.space_id AND s.project_id = m.project_id
        WHERE m.message_id = %s AND {visible}
        ORDER BY e.space_id, m.conversation_key, m.message_seq DESC
        LIMIT 2)
    SELECT {MESSAGE_COLS}, hit.space_id, hit.episode_id, hit.topic_ids
    FROM hit JOIN {schema}.messages m
      ON (m.project_id, m.conversation_key, m.message_seq) =
         (hit.project_id, hit.conversation_key, hit.message_seq)
    ORDER BY hit.space_id, hit.conversation_key, m.chunk_seq"""


def conversation_messages(schema: str, visible: str) -> str:
    covered = f"""SELECT 1 FROM {schema}.episodes e
        JOIN {schema}.spaces s ON s.id = e.space_id
        WHERE s.project_id = m.project_id AND e.conversation_key = m.conversation_key
          AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end AND {visible}"""
    return f"""WITH visible AS (
        SELECT DISTINCT m.project_id, m.conversation_key, m.message_seq
        FROM {schema}.messages m
        WHERE m.conversation_key = %s AND EXISTS ({covered})),
    page AS (
        SELECT * FROM visible ORDER BY message_seq DESC LIMIT %s)
    SELECT n.projects, {MESSAGE_COLS}
    FROM (SELECT count(DISTINCT project_id) AS projects FROM visible) n
    LEFT JOIN page ON true
    LEFT JOIN {schema}.messages m
      ON (m.project_id, m.conversation_key, m.message_seq) =
         (page.project_id, page.conversation_key, page.message_seq)
    ORDER BY m.message_seq, m.chunk_seq"""


def find_episode(schema: str, visible: str) -> str:
    return f"""SELECT {_EPISODE_COLS}
    FROM {schema}.episodes e JOIN {schema}.spaces s ON s.id = e.space_id
    WHERE e.id = %s AND e.episode_summary <> '' AND {visible}"""


def _vector_group(column: str) -> str:
    # A bytewise sort is enough for grouping IDs within one project. Across
    # projects, equal scores can also tie on conversation and sequence. Keep
    # the original input order for those ties, including at the top-k cutoff.
    return f"""project_id, CASE WHEN EXISTS (SELECT DISTINCT project_id FROM visible OFFSET 1)
                        THEN {column} END, {column} COLLATE "C" """


def _vector_candidates(messages: str, time_clause: str, *, turns: bool, single_space: bool) -> str:
    # A hash join can help across many conversations with one range each.
    # For a single visible range it can scan the entire message table, and
    # for split conversations it compares every message with every range.
    # Use parameterized range probes in both cases. Only one branch runs.
    column = "turn_embedding" if turns else "embedding"
    bounds = """m.project_id = e.project_id AND m.conversation_key = e.conversation_key
                  AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end"""
    covered = f"""split AS (
        SELECT NOT EXISTS (SELECT 1 FROM visible OFFSET 1)
            OR EXISTS (SELECT 1 FROM visible GROUP BY project_id, conversation_key
                       HAVING count(*) > 1) AS needed
    ), vectors AS NOT MATERIALIZED (
        SELECT m.id AS row_id, m.project_id, m.conversation_key, m.message_seq,
               m.chunk_seq, m.turn_seq, m.{column} AS vec
        FROM {messages} m WHERE m.{column} IS NOT NULL{time_clause}
    ), covered AS (
        SELECT m.*, e.id AS episode_id, e.space_id, e.topic_ids
        FROM visible e JOIN vectors m ON {bounds}
        WHERE NOT (SELECT needed FROM split)
        UNION ALL
        SELECT m.*, e.id AS episode_id, e.space_id, e.topic_ids
        FROM visible e CROSS JOIN LATERAL (
            SELECT * FROM vectors m WHERE {bounds} OFFSET 0
        ) m WHERE (SELECT needed FROM split)
    )"""
    # One Space has disjoint Episode ranges. Across Spaces choose the first
    # covering Episode before calculating the distance, once per physical row.
    source = "covered"
    if not single_space:
        source = "eligible"
        # row_id is the primary key. Turns get their own grouping order below.
        key = 'row_id COLLATE "C"' if turns else _vector_group("row_id")
        covered += f""", eligible AS (
        SELECT DISTINCT ON ({key}) * FROM covered
        ORDER BY {key}, space_id, episode_id
    )"""

    best = turn_order = ""
    if turns:
        # A single Space has one project. Only equality matters for grouping
        # conversation IDs here. Global ranking still uses the original collation.
        conv = 'conversation_key COLLATE "C"' if single_space else _vector_group("conversation_key")
        group = f"{conv}, turn_seq"
        best = f"DISTINCT ON ({group})"
        # Keep the best visible row even on partially backfilled or inconsistent Turns.
        turn_order = f"ORDER BY {group}, rank_value, message_seq, chunk_seq"

    # Keep the exact distance calculation below the global ORDER BY / LIMIT so
    # an approximate vector index cannot truncate the visible candidate set.
    return f"""{covered},
    candidates AS (
        SELECT {best} row_id, project_id, conversation_key, chunk_seq, turn_seq,
               episode_id, space_id, topic_ids, vec <=> %s::vector AS rank_value
        FROM {source}
        {turn_order} OFFSET 0)"""


def _message_terms(schema: str, query: str, params: list[Any]) -> tuple[str, str]:
    """Prepare an OR query and a separate priority for the SQL candidate cutoffs."""
    terms = message_rank_terms(query)
    config = f"{schema}.zh"
    if len(terms) < 2:
        # PostgreSQL can split a single identifier into multiple lexemes.
        if terms and "_" in terms[0]:
            params.extend([config, terms[0]])
            return "SELECT plainto_tsquery(%s::regconfig, %s) AS value", "r.raw_score"
        params.extend([config, query])
        return f"SELECT {_ANY_TERMS} AS value", "r.raw_score"

    # Only generated aliases go into the SQL. Parse each keyword once, keeping
    # compound identifiers like HTTP_409 a single alternative and a single vote.
    aliases = [f"term{i}" for i in range(len(terms))]
    columns = ", ".join(f"plainto_tsquery(%s::regconfig, %s) AS {name}" for name in aliases)
    for term in terms:
        params.extend([config, term])
    any_term = " || ".join(aliases)
    cte = f"SELECT *, {any_term} AS value FROM (SELECT {columns}) terms"
    count = " + ".join(f"(r.search_tsv @@ (SELECT {name} FROM q))::int" for name in aliases)
    # Mirror lexical_score before adding the capped bonus. Return raw_score
    # to fusion so the bonus never changes eligibility or reported relevance.
    priority = f"""r.raw_score / (r.raw_score + 0.1)
        + {EXTRA_KEYWORD_BONUS} * LEAST({MAX_EXTRA_KEYWORDS}, GREATEST(0, ({count}) - 1))"""
    return cte, priority


def message_hits(
    schema: str,
    space_ids: list[str] | None,
    query: str | list[float],
    top_k: int,
    filters: list[TopicFilter] | None,
    *,
    turns: bool = False,
) -> tuple[str, list[Any]]:
    """Rank only rows in visible Episode ranges, then load the winning messages."""
    visible, params = visible_episodes(space_ids)
    messages = f"{schema}.messages"
    episodes = f"{schema}.episodes"
    single_space = space_ids is not None and len(space_ids) == 1
    load = f"JOIN {messages} m ON m.project_id = hit.project_id AND m.id = hit.row_id"
    if isinstance(query, str):
        terms, priority = _message_terms(schema, query, params)
        query_cte = f", q AS ({terms})"
        # Match inside the projection so a common term does not cause a scan
        # of the entire GIN posting list for every visible Episode.
        score = """CASE WHEN m.search_tsv @@ (SELECT value FROM q)
                        THEN ts_rank_cd(m.search_tsv, (SELECT value FROM q)) END"""
        direction = "DESC"
        measure = "hit.raw_score"
        time_clause = filters_sql(filters, params, MESSAGE_TIME_COLUMNS)
        rows = f"""SELECT r.row_id, r.project_id, r.conversation_key, r.message_seq,
               r.chunk_seq, r.turn_seq, r.raw_score, {priority} AS rank_value,
               e.id AS episode_id, e.space_id, e.topic_ids
        FROM visible e JOIN LATERAL (
            SELECT m.id AS row_id, m.project_id, m.conversation_key, m.message_seq,
                   m.chunk_seq, m.turn_seq, m.search_tsv, {score} AS raw_score
            FROM {messages} m
            WHERE m.project_id = e.project_id
              AND m.conversation_key = e.conversation_key
              AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end{time_clause}
            OFFSET 0
        ) r ON r.raw_score IS NOT NULL"""
        if turns:
            rows = f"""SELECT DISTINCT ON (project_id, conversation_key, turn_seq) *
                FROM ({rows}) covered
                ORDER BY project_id, conversation_key, turn_seq, rank_value DESC,
                         message_seq, chunk_seq, space_id, episode_id"""
        elif not single_space:
            if space_ids:
                # Episode ranges cannot overlap within a Space. Each sort key
                # (score, conversation, chunk) has at most one copy per Space.
                # K * N therefore includes every source of the first K hits.
                # Across projects these keys can tie for different messages.
                # Leave the input to the final top-k sort intact in that case.
                rows += f""" ORDER BY rank_value DESC, conversation_key, chunk_seq
                    LIMIT CASE WHEN (SELECT count(DISTINCT project_id)
                                     FROM {schema}.spaces WHERE id = ANY(%s)) = 1
                               THEN %s END"""
                params.extend([list(space_ids), top_k * len(space_ids)])
            rows = f"""SELECT DISTINCT ON (project_id, row_id) * FROM ({rows}) covered
                ORDER BY project_id, row_id, space_id, episode_id"""
        candidates = f"candidates AS ({rows})"
    else:
        query_cte = ""
        time_clause = filters_sql(filters, params, MESSAGE_TIME_COLUMNS)
        candidates = _vector_candidates(
            messages, time_clause, turns=turns, single_space=single_space
        )
        params.append(_query_vector(query))
        direction = "ASC"
        measure = "1 - hit.rank_value"
        # Fetch only the winners by primary key. A hash join can reorder tied
        # hits with identical conversation and sequence across projects.
        load = f"""CROSS JOIN LATERAL (
        SELECT {MESSAGE_COLS} FROM {messages} m
        WHERE m.project_id = hit.project_id AND m.id = hit.row_id OFFSET 0
    ) m"""
    sequence = "turn_seq" if turns else "chunk_seq"

    statement = f"""WITH visible AS (
        SELECT s.project_id, e.conversation_key, e.message_seq_start, e.message_seq_end,
               e.id, e.space_id, e.topic_ids
        FROM {episodes} e JOIN {schema}.spaces s ON s.id = e.space_id
        WHERE {visible}){query_cte},
    {candidates},
    hit AS (
        SELECT * FROM candidates ORDER BY rank_value {direction}, conversation_key, {sequence}
        LIMIT %s)
    SELECT {MESSAGE_COLS}, hit.episode_id, hit.space_id, hit.topic_ids, {measure} AS measure
    FROM hit {load}
    ORDER BY hit.rank_value {direction}, hit.conversation_key, hit.{sequence}"""
    return statement, [*params, top_k]


# ---------- Episode and message storage, embedding updates ----------


def get_episodes(schema: str) -> str:
    return f"SELECT {_EPISODE_COLS} FROM {schema}.episodes e WHERE e.id = ANY(%s)"


def episode_messages(schema: str) -> str:
    return f"""SELECT {MESSAGE_COLS}
    FROM {schema}.episodes e
    JOIN {schema}.spaces s ON s.id = e.space_id
    JOIN {schema}.messages m ON m.project_id = s.project_id
        AND m.conversation_key = e.conversation_key
        AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
    WHERE e.id = %s ORDER BY m.message_seq, m.chunk_seq"""


def update_episode(schema: str) -> str:
    return f"""UPDATE {schema}.episodes SET episode_summary = %s, embedding = %s::vector
    WHERE id = %s"""


# Claim row embeddings independently. A later fragment of the same Turn may be
# accepted before an earlier embedding call returns.
CLAIM_VECTOR_ROWS = """SELECT id FROM unnest(%s::text[]) AS r(id)
    WHERE pg_try_advisory_xact_lock(hashtextextended(
        jsonb_build_array('source-row', current_schema(), r.id)::text, 0))"""
READ_PENDING_ROWS = f"""SELECT {MESSAGE_COLS} FROM messages m
    WHERE m.id = ANY(%s::text[]) AND m.embed_status IN ('pending', 'failed')
      AND m.embed_attempt < %s
    ORDER BY m.project_id, m.conversation_key, m.turn_seq, m.message_seq, m.chunk_seq"""
LOCK_ROW_INPUTS = """SELECT id, prefix, content FROM messages
    WHERE id = ANY(%s::text[])
    ORDER BY project_id, conversation_key, turn_seq, message_seq, chunk_seq FOR UPDATE"""


# One nonblocking transaction lock per turn for both acceptance and the timer. Read
# pending state in a *new* statement after acquiring it (READ COMMITTED).
_VECTOR_KEYS = """unnest(%s::text[], %s::text[], %s::bigint[])
    AS k(project_id, conversation_key, turn_seq)"""
CLAIM_VECTOR_TURNS = f"""SELECT k.* FROM {_VECTOR_KEYS}
    WHERE pg_try_advisory_xact_lock(hashtextextended(
        jsonb_build_array('source-vector', current_schema(), k.project_id,
                          k.conversation_key, k.turn_seq)::text, 0))"""


def _sealed_turn(schema: str = "") -> str:
    """Only the latest Turn can continue, and only while every original Space
    still holds the same unexpired tail. An Episode can stay open much longer.
    The outer query supplies one key k per Turn, not per chunk.
    """
    prefix = f"{schema}." if schema else ""
    return f"""(NOT EXISTS (
        SELECT 1 FROM {prefix}add_jobs j JOIN {prefix}spaces s ON s.id = j.space_id
        WHERE s.project_id = k.project_id AND j.conversation_key = k.conversation_key
          AND j.stage = {int(AddStage.EPISODE_OPEN)}
          AND (j.organize_result#>>'{{pending_turn,turn_seq}}')::bigint = k.turn_seq
          AND (j.organize_result#>>'{{pending_turn,until}}')::timestamptz > statement_timestamp()
        GROUP BY j.organize_result#>'{{pending_turn,space_ids}}'
        HAVING count(*) = jsonb_array_length(j.organize_result#>'{{pending_turn,space_ids}}')
    ) OR EXISTS (
        SELECT 1 FROM {prefix}messages later
        WHERE later.project_id = k.project_id AND later.conversation_key = k.conversation_key
          AND later.turn_seq > k.turn_seq
    ))"""


_VECTOR_ORDER = (
    """ORDER BY m.project_id, m.conversation_key, m.turn_seq, m.message_seq, m.chunk_seq"""
)
READ_VECTOR_ROWS = f"""WITH ready AS MATERIALIZED (
    SELECT k.* FROM {_VECTOR_KEYS} WHERE {_sealed_turn()}
      AND EXISTS (
          SELECT 1 FROM messages r
          WHERE r.project_id = k.project_id AND r.conversation_key = k.conversation_key
            AND r.turn_seq = k.turn_seq AND r.turn_embed_status IN ('pending','failed')
            AND r.turn_embed_attempt < %s
      )
)
SELECT {MESSAGE_COLS}, m.xmin::text AS version FROM messages m JOIN ready
    USING (project_id, conversation_key, turn_seq) {_VECTOR_ORDER}"""
LOCK_VECTOR_VERSIONS = f"""SELECT m.project_id, m.conversation_key, m.turn_seq, m.id,
    m.xmin::text AS version FROM messages m JOIN {_VECTOR_KEYS}
    USING (project_id, conversation_key, turn_seq) {_VECTOR_ORDER} FOR UPDATE OF m"""
SKIP_EMPTY_TURN_VECTORS = f"""UPDATE messages m
    SET turn_embedding = NULL, turn_embed_status = 'done', update_time = clock_timestamp()
    FROM {_VECTOR_KEYS}
    WHERE m.project_id = k.project_id AND m.conversation_key = k.conversation_key
      AND m.turn_seq = k.turn_seq AND m.turn_embed_status IN ('pending', 'failed')"""
VECTOR_TIMEOUTS = """SET LOCAL idle_in_transaction_session_timeout = '30s';
    SET LOCAL lock_timeout = '1s'"""


FLUSHED_TURN_KEYS = """SELECT DISTINCT m.project_id, m.conversation_key, m.turn_seq
    FROM episodes e JOIN spaces s ON s.id = e.space_id
    JOIN messages m ON m.project_id = s.project_id AND m.conversation_key = e.conversation_key
        AND m.message_seq = e.message_seq_end
    WHERE e.id = ANY(%s::text[]) AND m.turn_embed_status = 'pending'"""


# Exclude tails before applying LIMIT. Their own row vectors remain eligible.
_ROW_WAITING = "embed_status IN ('pending','failed') AND embed_attempt < %(max)s"
_TURN_WAITING = "turn_embed_status IN ('pending','failed') AND turn_embed_attempt < %(max)s"
_VECTOR_WORK = f"""SELECT k.project_id, k.conversation_key, k.turn_seq,
        min(update_time) AS updated, min(create_time) AS created,
        array_agg(id) FILTER (WHERE {_ROW_WAITING}) AS row_ids,
        bool_or({_TURN_WAITING}) AND {_sealed_turn()} AS turn_ready
    FROM messages k WHERE ({_ROW_WAITING}) OR ({_TURN_WAITING})
    GROUP BY k.project_id, k.conversation_key, k.turn_seq"""
PENDING_VECTOR_KEYS = f"""SELECT project_id, conversation_key, turn_seq, row_ids
    FROM ({_VECTOR_WORK}) work WHERE row_ids IS NOT NULL OR turn_ready
    ORDER BY updated, project_id, conversation_key, turn_seq LIMIT %(limit)s"""
VECTOR_BACKLOG = f"""SELECT COALESCE(sum(cardinality(row_ids)), 0)::bigint
        + count(*) FILTER (WHERE turn_ready) AS waiting,
        COALESCE(EXTRACT(EPOCH FROM now() - min(created)), 0)::float AS oldest_seconds
    FROM ({_VECTOR_WORK}) work WHERE row_ids IS NOT NULL OR turn_ready"""


def pending_message_vectors(schema: str) -> str:
    return f"""SELECT {MESSAGE_COLS} FROM {schema}.messages m
    WHERE m.embed_status IN ('pending', 'failed') AND m.embed_attempt < %s
    ORDER BY m.update_time, m.id LIMIT %s"""


def set_message_vector(schema: str) -> str:
    return f"""UPDATE {schema}.messages
    SET embedding = %s::vector, embed_status = %s,
        embed_attempt = embed_attempt + 1, update_time = clock_timestamp()
    WHERE id = %s AND embed_status IN ('pending', 'failed')"""


def pending_turns(schema: str) -> str:
    return f"""SELECT k.project_id, k.conversation_key, k.turn_seq
    FROM {schema}.messages k
    WHERE k.turn_embed_status IN ('pending', 'failed')
      AND k.turn_embed_attempt < %s
    GROUP BY k.project_id, k.conversation_key, k.turn_seq
    HAVING {_sealed_turn(schema)}
    ORDER BY min(k.update_time), k.project_id, k.conversation_key, k.turn_seq
    LIMIT %s"""


def set_turn_vector(schema: str) -> str:
    return f"""UPDATE {schema}.messages
    SET turn_embedding = %s::vector, turn_embed_status = %s,
        turn_embed_attempt = turn_embed_attempt + 1,
        update_time = clock_timestamp()
    WHERE project_id = %s AND conversation_key = %s AND turn_seq = %s
      AND turn_embed_status IN ('pending', 'failed')
      AND turn_embed_attempt < %s"""


def turn_messages(schema: str) -> str:
    return f"""SELECT {MESSAGE_COLS} FROM {schema}.messages m
    WHERE m.project_id = %s AND m.conversation_key = %s AND m.turn_seq = %s
    ORDER BY m.message_seq, m.chunk_seq"""


def delete_messages(schema: str) -> str:
    return f"""DELETE FROM {schema}.messages
    WHERE project_id = %s AND conversation_key = %s AND message_id = ANY(%s)
    RETURNING message_seq"""


# ---------- Add job claims, leases and retries ----------


# Follow only edges blocked by the claim gate. A failed S4 and an independent S2
# never participate. Start from active jobs, not the complete history of failures.
ADD_BLOCKERS = """
WITH RECURSIVE waiting AS (
    SELECT j.space_id, j.conversation_key, j.episode_id, j.stage, j.task_ids,
           j.update_time, p.episode_id AS prior, p.stage AS prior_stage,
           p.failed_stage, p.update_time AS failed_at,
           COALESCE(p.error->>'reason', p.error->>'type') AS reason
    FROM add_jobs j JOIN episodes e ON e.id = j.episode_id
    JOIN add_jobs p ON p.episode_id = e.previous_episode_id AND p.space_id=j.space_id
        AND p.conversation_key=j.conversation_key
    WHERE j.stage IN (1,3,4) AND (j.lease_until IS NULL OR j.lease_until <= now())
      AND (j.next_retry_time IS NULL OR j.next_retry_time <= now())
      AND (p.stage <= j.stage OR (p.stage=6 AND COALESCE(p.failed_stage,0)<=least(j.stage,3)))
), blocked AS (
    SELECT episode_id, prior AS blocker_id, failed_stage, reason,
           greatest(update_time, failed_at) AS since
    FROM waiting WHERE prior_stage=6
    UNION ALL
    SELECT w.episode_id, b.blocker_id, b.failed_stage, b.reason, greatest(w.update_time,b.since)
    FROM waiting w JOIN blocked b ON w.prior=b.episode_id
)
SELECT w.space_id, w.conversation_key, b.blocker_id, b.failed_stage, b.reason,
       min(b.since) AS blocked_since, count(DISTINCT task) AS affected_tasks,
       greatest(0,extract(epoch FROM now()-min(b.since)))::bigint AS wait_seconds,
       array_agg(DISTINCT b.episode_id) AS waiting_ids
FROM blocked b JOIN waiting w USING (episode_id)
CROSS JOIN LATERAL unnest(w.task_ids) AS task
GROUP BY w.space_id,w.conversation_key,b.blocker_id,b.failed_stage,b.reason
ORDER BY blocked_since, b.blocker_id"""


ADD_JOB_DIAGNOSIS = """
SELECT j.episode_id, j.stage, j.failed_stage, j.update_time, j.attempt, j.error,
       e.previous_episode_id, j.lease_until, j.next_retry_time,
       CASE WHEN j.stage=0 THEN 'open' WHEN j.stage=5 THEN 'completed'
            WHEN j.stage=6 THEN 'failed'
            WHEN j.lease_until > now() THEN 'running'
            WHEN j.next_retry_time > now() THEN 'retry_wait'
            WHEN j.stage<>2 AND (p.stage<=j.stage OR
                (p.stage=6 AND COALESCE(p.failed_stage,0)<=least(j.stage,3))) THEN 'waiting'
            WHEN j.lease_until IS NOT NULL THEN 'lease_expired'
            ELSE 'ready' END AS state
FROM add_jobs j JOIN episodes e ON e.id=j.episode_id
LEFT JOIN add_jobs p ON p.episode_id=e.previous_episode_id
WHERE j.space_id=%s AND e.space_id=j.space_id AND e.conversation_key=j.conversation_key
  AND j.episode_id=%s"""


REPLAY_ADD_JOB = """
UPDATE add_jobs SET stage=failed_stage, failed_stage=NULL, attempt=0, error=NULL,
    next_retry_time=NULL, update_time=clock_timestamp(),
    organize_result=organize_result - 's2_expirations' - 's4_expirations'
WHERE space_id=%s AND episode_id=%s AND stage=6 AND failed_stage BETWEEN 1 AND 4
  AND lease_token IS NULL AND lease_until IS NULL AND topic_ids='{}'
  AND NOT (coalesce(organize_result,'{}') ?| array['receipt','lanes'])
"""


JOB_FIELDS = tuple(AddJob.model_fields)


def task_jobs(schema: str) -> str:
    fields = ", ".join(
        _public_ids(schema, "j") + " AS topic_ids" if name == "topic_ids" else name
        for name in JOB_FIELDS
    )
    return f"""SELECT {fields} FROM {schema}.add_jobs j
    WHERE task_ids @> ARRAY[%s]::text[] ORDER BY accept_time, episode_id"""


def _predecessor_release(stage: AddStage) -> str:
    """Only inspect the winning job's predecessor. Later claims change its update_time."""
    if stage == AddStage.EXTRACT:
        return "NULL"
    # A skipped Episode can pass the S3 gate directly from extraction. Only a
    # finished predecessor (including a failed S4) releases the S4 gate.
    passed = {
        AddStage.SEGMENT: """v->>'event'='stage_done' AND v->>'stage'='segment'
            AND v#>>'{detail,next_stage}'='extract'""",
        AddStage.ORGANIZE_TOPICS: """v->>'event'='stage_done'
            AND v->>'stage' IN ('extract','organize_topics')
            AND v#>>'{detail,next_stage}' IN ('organize_entries','done')""",
        AddStage.ORGANIZE_ENTRIES: "v->>'event'='finished'",
    }[stage]
    return f"""(SELECT v->>'at'
        FROM jsonb_array_elements(claimable.prior_events) WITH ORDINALITY AS prior(v,n)
        WHERE {passed} ORDER BY n DESC LIMIT 1)"""


def _overview_queues(schema: str, *, scoped: bool = False) -> str:
    """One durable ticket per assigned Topic and field, shared with Formation.

    A live holder keeps priority even if an older failed job is manually replayed.
    Publishing overview_done removes only this Topic, in the header transaction.
    """
    prefix = f"{schema}." if schema else ""
    # Keep one narrow row per job, including predecessors with no pending fields.
    # Otherwise every recursive join can sort or hash the full drafts and Topic history.
    return f"""active_jobs AS (
        SELECT episode_id,space_id,accept_time,r.s4_hot AS hot,
            CASE WHEN stage=4 THEN previous_episode_id END AS prior,
            (plan->>'s4_started_at')::float8 AS started,
            r.s4_overview_holder AS holder,
            CASE WHEN stage=4 AND lease_until>now() THEN lease_token
                 WHEN stage=5 AND (r.formation_run->>'until')::float8
                    > extract(epoch from now()) THEN r.formation_run->>'token'
            END AS token,
            ARRAY(
                SELECT jsonb_build_object('tid',a#>>'{{topic,id}}','field',field)
                FROM jsonb_array_elements(plan->'assignments') a
                CROSS JOIN (VALUES ('topic_summary'),('topic_description')) f(field)
                WHERE nullif(plan->'attachment','null'::jsonb)<>'{{}}'::jsonb
                  AND a->>'overview_done' IS DISTINCT FROM 'true'
                  AND a#>>'{{topic,id}}' IS NOT NULL
                  AND NOT coalesce(a->'overview_fields' ? field,false)
            ) AS tickets
        FROM {prefix}add_jobs
        -- Extract from the large JSON value once. A non-object, like SQL NULL,
        -- supplies no plan but must not drop the predecessor or fail the poll.
        CROSS JOIN LATERAL jsonb_to_record(
            jsonb_path_query_first(organize_result, 'strict $ ? (@.type() == "object")')
        ) AS r(
            topic_plan jsonb,formation_plan jsonb,s4_hot jsonb,
            s4_overview_holder jsonb,formation_run jsonb)
        CROSS JOIN LATERAL (
            SELECT CASE WHEN stage=4 THEN r.topic_plan ELSE r.formation_plan END AS plan
        ) AS selected
        WHERE {"space_id=%s AND" if scoped else ""}
          (stage=4 OR (stage=5 AND organize_result ? 'formation_plan'
            AND (coalesce((organize_result#>>'{{formation_run,failures}}')::int,0)<3
                 {"OR episode_id=%s" if scoped else ""})))
    ), overview_order(episode_id,entered,depth) AS (
        -- A restored or reattached predecessor may now have a later timestamp
        -- than its successor. Never let that successor block its own S4 gate.
        SELECT j.episode_id,j.started,0
        FROM active_jobs j
        WHERE NOT EXISTS (SELECT FROM active_jobs p WHERE p.episode_id=j.prior)
        UNION ALL
        SELECT j.episode_id,greatest(p.entered,j.started),p.depth+1
        FROM active_jobs j JOIN overview_order p ON p.episode_id=j.prior
    ), overview_positions AS MATERIALIZED (
        SELECT episode_id,tid,field,
            row_number() OVER (PARTITION BY space_id,tid,field ORDER BY
                (holder->>'token'=token AND holder->'fields'->tid ? field) IS TRUE DESC,
                entered NULLS FIRST,depth,accept_time,episode_id) AS pos
        FROM active_jobs JOIN overview_order USING (episode_id)
        CROSS JOIN LATERAL unnest(tickets) ticket
        CROSS JOIN LATERAL (SELECT ticket->>'tid' AS tid,ticket->>'field' AS field) f
    )"""


OVERVIEW_HEADS = f"""WITH RECURSIVE {_overview_queues("", scoped=True)}
SELECT tid,field FROM overview_positions WHERE episode_id=%s AND pos=1"""


def _independent_work() -> str:
    # Mirror mute_deferred on the persisted plan. A partial publication can leave
    # queue_only=false even when a worker has already finished every free edit.
    return """CASE WHEN plan IS NULL THEN j.organize_result#>>'{s4_hot,queue_only}'='false'
            OR EXISTS (SELECT FROM destinations d WHERE d.episode_id=j.episode_id
                AND NOT EXISTS (SELECT FROM blocked b WHERE b.op=d.op))
        WHEN nullif(plan->'attachment','null'::jsonb)<>'{}'::jsonb AND EXISTS (
            SELECT FROM jsonb_array_elements(plan->'assignments') a
            WHERE a->>'overview_done' IS DISTINCT FROM 'true' AND (a#>>'{topic,id}' IS NULL OR EXISTS (
                SELECT FROM overview_positions p WHERE p.episode_id=j.episode_id
                AND p.tid=a#>>'{topic,id}' AND p.pos=1))) THEN true
        ELSE EXISTS (
            WITH waiting AS (
                SELECT d.key, jsonb_agg(e.id) AS entries FROM blocked b
                CROSS JOIN LATERAL jsonb_each(
                    j.organize_result#>'{s4_hot,groups}'->(b.op::int-1)->'drafts') d
                CROSS JOIN LATERAL jsonb_array_elements_text(d.value->'entries') e(id)
                GROUP BY d.key
            ), drafts AS (
                SELECT jsonb_array_elements(plan#>'{staging_episode,drafts}') AS draft
                UNION ALL
                SELECT jsonb_array_elements(ep->'drafts')
                FROM jsonb_array_elements(plan->'assignments') a
                CROSS JOIN LATERAL jsonb_array_elements(a->'episodes') ep
                WHERE nullif(plan->'staging_episode','null'::jsonb) IS NULL
            )
            SELECT FROM drafts LEFT JOIN waiting w ON w.key=draft->>'draft_id'
            WHERE draft->>'committed' IS DISTINCT FROM 'true'
                AND NOT coalesce((plan->'pending_routes') ? (draft->>'draft_id'),false) AND
                (w.key IS NULL OR EXISTS (
                    SELECT FROM jsonb_array_elements_text(draft->'retry_entry_ids') k(id)
                    WHERE NOT w.entries ? k.id))
        ) END"""


def _edit_queues(schema: str, *, scoped: bool = False) -> str:
    # Compute queue positions once per poll, including heads that are still backing off.
    # Normal S4 and detached Formation share both the FIFO and the lease fence.
    prefix = f"{schema}." if schema else ""
    return f"""RECURSIVE {_overview_queues(schema, scoped=scoped)}, waiters AS MATERIALIZED (
        SELECT episode_id,space_id,hot,
            row_number() OVER (PARTITION BY space_id ORDER BY
                coalesce((hot->>'entered')::float8,0),accept_time,episode_id) AS pos,
            token=hot->>'holder' AS holding
        FROM active_jobs WHERE hot IS NOT NULL
    ), operations AS (
        SELECT w.space_id,w.episode_id,w.pos,w.holding,w.hot,g.pos AS op,
            g.item->'failure' AS f
        FROM waiters w
        CROSS JOIN LATERAL jsonb_array_elements(w.hot->'groups') WITH ORDINALITY g(item,pos)
    ), roots AS (
        SELECT *, (f->>'entry_type')||':'||k.id AS root,
            f->'experience_actions'->k.id AS edit
        FROM operations
        CROSS JOIN LATERAL jsonb_array_elements_text(coalesce(f->'roots',f->'entry_ids')) k(id)
        WHERE f->>'reason'='version_conflict'
          AND coalesce(f->>'overwrite','false')='false'
          AND (coalesce(f->>'write_type','') IN ('','modify')
               OR (f->>'entry_type'='experience' AND f->>'write_type' IN ('update','refute')))
    ), seeds(space_id,episode_id,pos,held,op,id,opts) AS MATERIALIZED (
        -- Key-only leases cannot dispatch individual operations or follow successors.
        SELECT space_id,episode_id,pos,holding AND coalesce(hot->'held',hot->'keys') ? k.id,
            0::bigint,k.id,NULL::jsonb
        FROM waiters CROSS JOIN LATERAL jsonb_array_elements_text(hot->'keys') k(id)
        WHERE coalesce(jsonb_array_length(hot->'groups'),0)=0
        UNION ALL
        -- Decision routes are stored in group order per root. Old receipts may
        -- predate that cache. Never parse free-form timestamps in a claim query.
        SELECT space_id,episode_id,pos,holding AND hot->'held' ? root,op,root,
            CASE WHEN f->>'entry_type'='decision' AND f ? 'roots' THEN coalesce(
                hot->'routes'->root->(row_number() OVER (
                    PARTITION BY episode_id,root ORDER BY op)::int-1),
                jsonb_build_object('mode',f->'target_mode','historical',f->'historical_ref',
                    'topics',coalesce(nullif(f->'topic_ids','null'::jsonb),'[]'::jsonb)))
            WHEN edit->>'destination_id' IS NOT NULL AND jsonb_typeof(edit->'split_topics')='array'
                THEN jsonb_build_object('destination',edit->'destination_id','topics',edit->'split_topics')
            END
        FROM roots
    ), revisions(space_id,episode_id,pos,held,op,id,opts,path) AS (
        SELECT space_id,episode_id,pos,held,op,id,opts,ARRAY[]::text[]
        FROM seeds WHERE id LIKE 'decision:%%'
        UNION ALL
        SELECT r.space_id,r.episode_id,r.pos,r.held,r.op,'decision:'||n.id,r.opts,r.path||r.id
        FROM revisions r
        LEFT JOIN {prefix}project_entries e ON e.id=substr(r.id,10)
            AND e.space_id=r.space_id AND e.entry_type='decision'
        LEFT JOIN LATERAL (
            SELECT e.extra->'topic_successors'->>t.id AS id
            FROM jsonb_array_elements_text(r.opts->'topics') WITH ORDINALITY t(id,pos)
            WHERE e.extra->'topic_successors' ? t.id ORDER BY pos LIMIT 1
        ) branch ON true
        LEFT JOIN {prefix}project_entries n ON n.space_id=r.space_id
            AND r.opts IS NOT NULL AND n.entry_type='decision' AND n.id=coalesce(branch.id,
                CASE WHEN e.status=1 THEN coalesce(e.extra->>'successor_id',e.parent_decision_id) END)
            AND NOT ('decision:'||n.id=ANY(r.path))
            AND (r.opts->>'historical' IS DISTINCT FROM 'true' OR e.extra ? 'correction_id')
            AND (branch.id IS NOT NULL OR e.extra->>'successor_kind'='modify'
                OR (r.opts->>'mode' IS DISTINCT FROM 'fixed' AND
                    ((r.opts->>'epoch')::float8 > extract(epoch from n.chat_time)::float8
                    OR ((r.opts->>'epoch')::float8 = extract(epoch from n.chat_time)::float8
                        AND NOT coalesce(r.opts->>'conversation'=n.extra->>'conversation_id'
                            AND jsonb_typeof(n.extra->'message_seq')='number'
                            AND jsonb_typeof(r.opts->'seq')='number'
                            AND r.opts->'seq'<n.extra->'message_seq',false)))))
        WHERE r.id IS NOT NULL
    ), destinations AS MATERIALIZED (
        SELECT space_id,episode_id,pos,held,op,path[cardinality(path)] AS id
        FROM revisions WHERE id IS NULL
        UNION ALL
        SELECT s.space_id,s.episode_id,s.pos,s.held,s.op,coalesce('experience:'||d.id,s.id)
        FROM seeds s LEFT JOIN {prefix}project_entries d ON d.id=s.opts->>'destination'
            AND d.space_id=s.space_id AND d.entry_type='experience' AND d.status=0
            AND d.extra->>'split_from'=substr(s.id,12)
            AND jsonb_array_length(s.opts->'topics')>0
            AND d.topic_ids @> ARRAY(SELECT jsonb_array_elements_text(s.opts->'topics'))
        WHERE s.id LIKE 'experience:%%'
    ), positions AS (
        SELECT episode_id,op,pos,min(pos) OVER q AS first_pos,
            max(pos) FILTER (WHERE held) OVER q AS holder
        FROM destinations WINDOW q AS (PARTITION BY space_id,id)
    ), waiting_ops AS (
        SELECT episode_id,op FROM positions WHERE pos>first_pos OR pos<holder
        UNION
        -- Mirror entry_hot.defer_groups. Propagate only through resolved roots
        -- of this job. UNION deduplicates operations and stops cycles.
        SELECT peer.episode_id,peer.op FROM waiting_ops w
        JOIN destinations d ON d.episode_id=w.episode_id AND d.op=w.op
        JOIN destinations peer ON peer.episode_id=d.episode_id AND peer.id=d.id AND peer.op<>d.op
    )"""


def _ready_edit() -> str:
    # If a multi-root edit is blocked, only independent work in the saved
    # plan may proceed. acquire() rechecks the queue after locking its targets.
    return f"""AND ((
            NOT EXISTS (SELECT FROM overview_positions p WHERE p.episode_id=j.episode_id AND p.pos>1)
            AND NOT EXISTS (SELECT FROM waiting_ops WHERE episode_id=j.episode_id))
        OR EXISTS (
            WITH blocked AS MATERIALIZED (
                SELECT DISTINCT op FROM waiting_ops WHERE episode_id=j.episode_id
            ), work AS (
                SELECT CASE WHEN j.stage=4 THEN j.organize_result->'topic_plan'
                    ELSE j.organize_result->'formation_plan' END AS plan
            )
            SELECT 1 FROM work WHERE NOT EXISTS (SELECT FROM blocked WHERE op=0)
                AND {_independent_work()}))"""


# A forced manual retry includes its own previously exhausted owner, but
# other exhausted plans must not block live work.
FORMATION_EDIT_READY = f"""WITH {_edit_queues("", scoped=True)}
SELECT 1 FROM add_jobs j WHERE j.episode_id=%s {_ready_edit()}"""


def claim_job(schema: str, stage: AddStage, *, limit_inflight: bool) -> str:
    # The stage is a literal, not a parameter, so the plan uses the partial claim index.
    # A previous Episode that failed keeps its failed stage in failed_stage (stage 6 says
    # only that it failed), so later Episodes of its conversation wait on it at the failed
    # stage and above, except that a terminal S4 no longer blocks its successor.
    # SKIP LOCKED keeps claims apart. user_inflight_limit caps how many jobs one user
    # holds at once, so a bulk import cannot occupy every thread.
    gate = ""
    expiration = ""
    if stage in (AddStage.EXTRACT, AddStage.ORGANIZE_ENTRIES):
        counter = f"s{int(stage)}_expirations"
        # Count consecutive lost leases for this stage only. A normal release
        # breaks the streak without invalidating checkpoints or retry budgets.
        fresh = f"j.organize_result - '{counter}'"
        expiration = f"""organize_result = CASE WHEN j.lease_until IS NULL THEN {fresh}
            ELSE COALESCE(j.organize_result,'{{}}'::jsonb) || jsonb_build_object(
                '{counter}',COALESCE((j.organize_result->>'{counter}')::int,0)+1)
            END,"""
    if stage != AddStage.EXTRACT:
        gate = f"""LEFT JOIN {schema}.add_jobs p ON p.episode_id = j.previous_episode_id
            WHERE (p.episode_id IS NULL
                   OR (p.stage <> {int(AddStage.FAILED)} AND p.stage > {int(stage)})
                   OR (p.stage = {int(AddStage.FAILED)}
                       AND COALESCE(p.failed_stage, 0) > {min(int(stage), 3)}))
              AND"""
    busy_cte = ""
    busy_filter = ""
    if limit_inflight:
        busy_cte = f"""busy AS (
                    SELECT user_id FROM {schema}.add_jobs
                    WHERE lease_until > now()
                    GROUP BY user_id HAVING count(*) >= %(inflight_limit)s
                ),
                """
        busy_filter = "AND j.user_id NOT IN (SELECT user_id FROM busy)"
    prior = "p.stage_events" if gate else "NULL::jsonb"
    queues = _edit_queues(schema) + ", " if stage == AddStage.ORGANIZE_ENTRIES else ""
    return f"""WITH {queues}{busy_cte}claimable AS (
        SELECT j.episode_id, {prior} AS prior_events FROM {schema}.add_jobs j
        {gate or "WHERE"} j.stage = {int(stage)}
          AND (j.lease_until IS NULL OR j.lease_until < now())
          AND (j.next_retry_time IS NULL OR j.next_retry_time <= now())
          {busy_filter}
          {_ready_edit() if stage == AddStage.ORGANIZE_ENTRIES else ""}
        ORDER BY j.accept_time, j.episode_id
        LIMIT 1 FOR UPDATE OF j SKIP LOCKED)
    UPDATE {schema}.add_jobs j
    SET {expiration} lease_token = %(token)s, lease_until = now() + %(lease)s, update_time = now(),
        stage_events = j.stage_events || jsonb_build_object(
            'event', 'claimed', 'at', clock_timestamp(),
            'stage', %(label)s::text, 'attempt', j.attempt,
            'detail', jsonb_build_object('label', %(label)s::text,
                 'token', %(token)s::text, 'timing', jsonb_build_object(
                     'enqueued_at', j.update_time, 'lease_expired_at', j.lease_until,
                     'has_predecessor', claimable.prior_events IS NOT NULL,
                     'predecessor_at', {_predecessor_release(stage)})))
    FROM claimable WHERE j.episode_id = claimable.episode_id
    RETURNING {", ".join(f"j.{name}" for name in JOB_FIELDS)}"""


_HELD_JOB = """WHERE episode_id = %s AND stage = %s AND lease_token = %s
    AND lease_until > clock_timestamp()"""


SAVE_EXTRACT_CHECKPOINT = """UPDATE add_jobs SET drafts=%s,
    organize_result=coalesce(organize_result,'{}'::jsonb) || jsonb_build_object('extract',%s::jsonb),
    update_time=clock_timestamp()
    WHERE episode_id=%s AND stage=2 AND lease_token=%s AND lease_until>clock_timestamp()"""


def renew_job(schema: str) -> str:
    return f"""UPDATE {schema}.add_jobs SET lease_until=clock_timestamp()+%s
        WHERE episode_id=%s AND stage=%s AND lease_token=%s AND lease_until>clock_timestamp()"""


def job_event(schema: str) -> str:
    return f"""UPDATE {schema}.add_jobs SET stage_events = stage_events || jsonb_build_object(
         'event',%s::text,'at',clock_timestamp(),'stage',%s::text,'attempt',%s::int,'detail',%s::jsonb)
         WHERE episode_id=%s"""


def expire_job(schema: str, stage: AddStage) -> str:
    extracting = stage == AddStage.EXTRACT
    reason = "LEASE_EXPIRED" if extracting else "PREPARE_FAILED"
    message = (
        "Project memory extraction lease expired repeatedly"
        if extracting
        else "Project memory organization failed"
    )
    return f"""UPDATE {schema}.add_jobs
        SET stage=6, failed_stage={int(stage)}, lease_token=NULL, lease_until=NULL, next_retry_time=NULL,
            error=jsonb_build_object('code',50001,'reason','{reason}','message','{message}',
               'origin',jsonb_build_object('stage','{stage.name.lower()}','episode_id',episode_id)),
            stage_events=(stage_events - -1) || jsonb_build_object('event','finished',
               'stage','failed','at',clock_timestamp(),'attempt',attempt,
               'detail',jsonb_build_object('outcome','failed','reason','LEASE_EXPIRED'))
        WHERE episode_id=%s AND stage={int(stage)} AND lease_token=%s"""


def advance_job(schema: str, stage: AddStage) -> str:
    # A split may have moved our predecessor to its last segment. All new
    # segments skip S1, so refresh once here, before S3/S4 need the exact tail.
    refresh = ""
    if stage == AddStage.SEGMENT:
        refresh = f"""previous_episode_id = (
            SELECT e.previous_episode_id FROM {schema}.episodes e WHERE e.id = j.episode_id
        ), """
    return f"""UPDATE {schema}.add_jobs j
    SET {refresh}stage = %s, user_id = %s, task_ids = %s, drafts = %s,
        organize_result = %s, topic_ids = %s, attempt = 0, error = NULL,
        failed_stage = NULL, lease_token = NULL, lease_until = NULL,
        next_retry_time = NULL, update_time = now()
    {_HELD_JOB}"""


def fail_job(schema: str) -> str:
    return f"""UPDATE {schema}.add_jobs
    SET attempt = attempt + 1,
        stage = CASE WHEN attempt + 1 >= %s THEN {int(AddStage.FAILED)}
                     ELSE stage END,
        failed_stage = CASE WHEN attempt + 1 >= %s THEN stage
                            ELSE failed_stage END,
        error = %s, lease_token = NULL, lease_until = NULL,
        next_retry_time = NULL, update_time = now()
    {_HELD_JOB} RETURNING stage, next_retry_time"""


def release_for_pool(schema: str) -> str:
    # The claim's copy can predate a committed repair or publication.
    # Leave all durable progress in place when no slot was available.
    return f"""UPDATE {schema}.add_jobs
    SET lease_token = NULL, lease_until = NULL, next_retry_time = now() + %s,
        error = NULL, update_time = now()
    {_HELD_JOB} RETURNING stage, next_retry_time"""


def retry_job(schema: str) -> str:
    return f"""UPDATE {schema}.add_jobs
    SET attempt = CASE WHEN %s THEN attempt + 1 ELSE attempt END,
        stage = CASE WHEN %s AND attempt + 1 >= %s
                     THEN {int(AddStage.FAILED)} ELSE stage END,
        failed_stage = CASE WHEN %s AND attempt + 1 >= %s THEN stage
                            ELSE failed_stage END,
        error = %s, drafts = %s, organize_result = CASE WHEN stage=4 AND
            (organize_result ? 's4_checkpoint' OR organize_result ? 's4_hot') THEN organize_result ELSE %s::jsonb END,
        lease_token = NULL, lease_until = NULL,
        next_retry_time = now() + %s, update_time = now()
    {_HELD_JOB} RETURNING stage, next_retry_time"""


# ---------- Episode closure and splitting ----------


def due_jobs(schema: str) -> str:
    return f"""SELECT episode_id FROM {schema}.add_jobs
    WHERE stage = {int(AddStage.EPISODE_OPEN)} AND close_due_time <= now()
    ORDER BY close_due_time, episode_id LIMIT %s"""


def open_jobs(schema: str, space_id: str, conversation_key: str | None) -> tuple[str, list[Any]]:
    where, params = "space_id = %s", [space_id]
    if conversation_key is not None:
        where += " AND conversation_key = %s"
        params.append(conversation_key)
    return (
        f"""SELECT episode_id FROM {schema}.add_jobs
    WHERE stage = {int(AddStage.EPISODE_OPEN)} AND {where}
    ORDER BY accept_time, episode_id""",
        params,
    )


def close_jobs(schema: str, chosen: str) -> str:
    return f"""WITH due AS ({chosen} FOR UPDATE SKIP LOCKED)
    UPDATE {schema}.add_jobs j
    SET stage = {int(AddStage.SEGMENT)}, close_due_time = NULL, update_time = now()
    FROM due WHERE j.episode_id = due.episode_id RETURNING j.episode_id"""


def lock_add_job(schema: str = "") -> str:
    prefix = f"{schema}." if schema else ""
    return f"SELECT 1 FROM {prefix}add_jobs WHERE episode_id = %s FOR UPDATE"


def shrink_episode(schema: str) -> str:
    return f"""UPDATE {schema}.episodes
        SET message_seq_start = %s, message_seq_end = %s, first_chat_time = %s,
            last_chat_time = %s
        WHERE id = %s"""


def insert_episodes(schema: str) -> str:
    return f"""INSERT INTO {schema}.episodes (id, space_id, conversation_key,
            message_seq_start, message_seq_end, previous_episode_id,
            first_chat_time, last_chat_time) VALUES %s"""


def insert_split_jobs(schema: str) -> str:
    return f"""INSERT INTO {schema}.add_jobs (stage, user_id, task_ids,
            drafts, organize_result, topic_ids, episode_id, space_id,
            conversation_key, accept_time, stage_events, previous_episode_id)
        VALUES %s"""


def relink_episodes(schema: str) -> str:
    return f"""UPDATE {schema}.episodes SET previous_episode_id = %s
        WHERE previous_episode_id = %s AND NOT (id = ANY(%s))"""


# Called under the Add Space lock, before any member of an operation is changed.
LOCK_ENTRY_DEPENDENCIES = """SELECT id, space_id, entry_type, topic_ids, status, version,
 CASE WHEN entry_type='experience' THEN COALESCE(extra->>'item_version', '1') END AS item_version
FROM project_entries WHERE id=ANY(%s::text[]) ORDER BY id FOR UPDATE"""

DETACH_EXPERIENCE_BRANCH = """UPDATE project_entries
SET topic_ids=%s, version=version+1, update_time=clock_timestamp()
WHERE id=%s AND space_id=%s AND entry_type='experience'"""

SAVE_ENTRY_REPAIR = """UPDATE add_jobs SET drafts=%s, organize_result=organize_result || %s::jsonb
WHERE episode_id=%s AND stage=4 AND lease_token=%s AND lease_until > clock_timestamp()"""

REASSIGN_ENTRY_JOB = """UPDATE add_jobs SET stage=3,
organize_result=organize_result - 'retry' - 's4_hot' - 's4_checkpoint' - 'entries_failed'
WHERE episode_id=%s AND stage=5"""

SAVE_ENTRY_CHECKPOINT = """UPDATE add_jobs SET organize_result = organize_result || %s::jsonb
WHERE episode_id=%s AND stage=4 AND lease_token=%s AND lease_until > clock_timestamp()"""

# One owner can request several queue positions, even for entries that do not
# exist yet. Sort the actual lock IDs, independent of call-site or entry order.
HOT_OWNER = """SELECT organize_result->'s4_hot' AS hot FROM add_jobs
WHERE episode_id=%s AND space_id=%s AND organize_result ? 's4_hot' FOR UPDATE"""

LOCK_HOT_TARGETS = """SELECT pg_advisory_xact_lock(lock_id) FROM (
    SELECT DISTINCT hashtextextended(
        jsonb_build_array(current_schema(), 's4_hot', %s::text, target)::text, 0) AS lock_id
    FROM unnest(%s::text[]) AS keys(target) ORDER BY lock_id
) AS locks"""

HOT_DECISION_PARENTS = """SELECT id,parent_decision_id FROM project_entries
WHERE space_id=%s AND entry_type='decision' AND status=1 AND parent_decision_id IS NOT NULL
AND id=ANY(%s::text[])"""

S4_TOPIC_HEADERS = "SELECT id,topic_name,topic_summary FROM topics WHERE space_id=%s AND id=ANY(%s)"

S4_TOPIC_TIMELINE = """SELECT t.id, x.content, x.chat_time FROM topics t
            CROSS JOIN LATERAL (
              SELECT content, chat_time FROM project_entries e
              WHERE e.space_id=t.space_id AND e.entry_type='timeline' AND e.status=0
              AND e.topic_ids @> ARRAY[t.id] ORDER BY e.chat_time DESC, e.id LIMIT %s
            ) x WHERE t.space_id=%s AND t.id=ANY(%s)"""

HOT_EXPERIENCE_BRANCHES = """SELECT id,topic_ids,extra->>'split_from' AS source
FROM project_entries WHERE space_id=%s AND entry_type='experience' AND status=0 AND id=ANY(%s)"""

HOT_WAITERS = """SELECT episode_id, organize_result->'s4_hot' AS hot,
    CASE WHEN stage=4 AND lease_until>clock_timestamp() THEN lease_token
         WHEN stage=5 AND (organize_result->'formation_run'->>'until')::float8 >
             extract(epoch from clock_timestamp()) THEN organize_result->'formation_run'->>'token'
    END AS token
FROM add_jobs WHERE space_id=%s AND organize_result ? 's4_hot'
AND (stage=4 OR (stage=5 AND organize_result ? 'formation_plan'
    AND coalesce((organize_result->'formation_run'->>'failures')::int,0)<3))
ORDER BY COALESCE((organize_result#>>'{s4_hot,entered}')::float8,0),accept_time,episode_id"""

HOT_HOLD = """UPDATE add_jobs SET organize_result=organize_result || %s::jsonb
WHERE episode_id=%s AND ((stage=4 AND lease_token=%s AND lease_until>clock_timestamp())
 OR (stage=5 AND organize_result->'formation_run'->>'token'=%s AND
 (organize_result->'formation_run'->>'until')::float8 > extract(epoch from clock_timestamp())))"""

KEEP_FORMATION_SESSION = "SET idle_session_timeout = 0"
TRY_FORMATION_SESSION = "SELECT pg_backend_pid(), pg_try_advisory_lock(%s)"
FORMATION_SESSION_HELD = """SELECT 1 FROM pg_catalog.pg_locks WHERE locktype='advisory' AND granted
    AND mode='ExclusiveLock' AND pid=%s AND classid=%s AND objid=%s AND objsubid=1"""


PLANNING_HELD = """SELECT 1 FROM add_jobs WHERE episode_id=%s AND space_id=%s
AND organize_result->'formation_planning'->>'token'=%s
AND (organize_result->'formation_planning'->>'until')::float8 > extract(epoch from clock_timestamp())"""

FINISH_PLANNING = """UPDATE add_jobs SET organize_result=(organize_result-'formation_planning')
    || %s::jsonb WHERE episode_id=%s AND organize_result->'formation_planning'->>'token'=%s
AND (organize_result->'formation_planning'->>'until')::float8 > extract(epoch from clock_timestamp())"""
