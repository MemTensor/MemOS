"""PostgreSQL + pgvector implementation of project memory storage.

Module-level API shared with the Add plugin, which installs and writes the same schema:
SCHEMA, INIT_SQL, _INIT_LOCK_KEY, render_ddl, required_extensions, install_schema and
write_change_set (runs in the caller's transaction).

PostgresProjectDB names its tables with config.schema_name.
"""

import json
import re
import threading
import uuid

from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from memos.configs.project_db import PostgresProjectDBConfig
from memos.dependency import require_python_package
from memos.log import get_logger
from memos.project_dbs.base import BaseProjectDB
from memos.project_dbs.exceptions import (
    AmbiguousConversationError,
    LeaseLostError,
    ProjectDBError,
    QueryAbortedError,
    SpaceNotFoundError,
    UpdateConflictError,
)
from memos.project_dbs.item import (
    AddJob,
    AddStage,
    AnyEntry,
    ConversationMessage,
    EntryHit,
    EntryStatus,
    Episode,
    EpisodeHit,
    EvidenceMessage,
    Message,
    MessageHit,
    MessageRowHit,
    Page,
    SearchHit,
    SourceMessage,
    Space,
    Topic,
    TopicChangeResult,
    TopicChangeSet,
    TopicFilter,
)
from memos.project_dbs.message_rows import rebuild_messages
from memos.project_dbs.postgres_rows import (
    _ENTRY_COLS,
    _TOPIC_COLS,
    ENTRY_TIME_COLUMNS,
    MESSAGE_TIME_COLUMNS,
    RECENT_ORDER,
    SCHEMA,
    TOPIC_ORDER,
    TOPIC_TIME_COLUMNS,
    attach_entries,
    entries_from_rows,
    filters_sql,
    load_entries_by_id,
    topic_from_row,
)
from memos.project_dbs.postgres_writer import (
    forget_topics,
    refresh_topic_ranks,
    tuple_cursor,
    write_change_set,
)


__all__ = [
    "INIT_SQL",
    "MIGRATIONS",
    "SCHEMA",
    "_ENTRY_COLS",
    "_INIT_LOCK_KEY",
    "_TOPIC_COLS",
    "PostgresProjectDB",
    "install_schema",
    "migrate_schema",
    "render_ddl",
    "required_extensions",
    "write_change_set",
]

logger = get_logger(__name__)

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


def install_schema(cursor: Any, ddl: str, schema: str = SCHEMA) -> str:
    """Create the schema when project_entries is missing; a current install is left untouched so
    a restart needs no DDL privileges. Run in one transaction under _INIT_LOCK_KEY. Returns
    "created" or "current"."""
    with tuple_cursor(cursor) as cur:
        cur.execute("SELECT to_regclass(%s)", (f"{schema}.project_entries",))
        if cur.fetchone()[0] is None:
            cur.execute(ddl)
            return "created"
    return "current"


def migrate_schema(
    cursor: Any,
    migrations: tuple[tuple[str, str], ...] = MIGRATIONS,
    schema: str = SCHEMA,
    *,
    created: bool = False,
) -> list[str]:
    """Apply the migrations this install has not run yet; returns their versions.

    `created` says `install_schema` just built the schema from the current DDL: every version is
    recorded as applied without running it. Otherwise each pending migration runs once, in
    order, inside the caller's transaction, so a failure leaves nothing half applied."""
    with tuple_cursor(cursor) as cur:
        cur.execute(
            f"""CREATE TABLE IF NOT EXISTS {schema}.schema_migrations (
                    version      TEXT PRIMARY KEY,
                    applied_time TIMESTAMPTZ NOT NULL DEFAULT CURRENT_TIMESTAMP
                )"""
        )
        cur.execute(f"SELECT version FROM {schema}.schema_migrations")
        applied = {row[0] for row in cur.fetchall()}
        pending = [(version, body) for version, body in migrations if version not in applied]
        if not pending:
            return []
        if not created:
            for version, body in pending:
                cur.execute(re.sub(rf"\b{SCHEMA}\b", schema, body))
                cur.execute(
                    f"INSERT INTO {schema}.schema_migrations (version) VALUES (%s)", (version,)
                )
        else:
            for version, _ in pending:
                cur.execute(
                    f"""INSERT INTO {schema}.schema_migrations (version) VALUES (%s)
                        ON CONFLICT DO NOTHING""",
                    (version,),
                )
        return [version for version, _ in pending]


# ---------- rows of the retrieval reads: Episodes, messages ----------
_EPISODE_FIELDS = ("id", "space_id", "conversation_key", "message_seq_start", "message_seq_end",
                   "previous_episode_id", "topic_ids", "episode_summary", "content",
                   "first_chat_time", "last_chat_time", "create_time")  # fmt: skip
_EPISODE_COLS = ", ".join(f"e.{name}" for name in _EPISODE_FIELDS)
# The columns of a messages row a Message takes; its two vectors are written and read on their own.
_ROW_FIELDS = tuple(
    name for name in Message.model_fields if name not in ("embedding", "turn_embedding")
)
_ROW_COLS = ", ".join(f"m.{name}" for name in _ROW_FIELDS)
# A row read through the first Episode visible in the given spaces.
_HIT_COLS = f"{_ROW_COLS}, e.id AS episode_id, e.space_id, e.topic_ids"
_HIT_FIELDS = (*_ROW_FIELDS, "episode_id", "space_id", "topic_ids")
# Any query term matches: plainto_tsquery ANDs the terms, so turn & into |.
# Parameters: the text search configuration, the query text.
_ANY_TERMS = "replace(plainto_tsquery(%s::regconfig, %s)::text, ' & ', ' | ')::tsquery"


def _vector_text(query_vec: list[float]) -> str:
    """A query vector as JSON text, the way retrieval sends it."""
    return json.dumps([float(x) for x in query_vec], allow_nan=False)


def _episode(row: tuple) -> Episode:
    return Episode.model_validate(dict(zip(_EPISODE_FIELDS, row, strict=True)))


def _row(row: tuple) -> Message:
    return Message.model_validate(dict(zip(_ROW_FIELDS, row, strict=True)))


def _hit(row: tuple) -> MessageRowHit:
    return MessageRowHit(row=_row(row[: len(_ROW_FIELDS)]), score=row[-1], **_hit_tail(row))


def _hit_tail(row: tuple) -> dict:
    tail = _HIT_FIELDS[len(_ROW_FIELDS) :]
    return dict(zip(tail, row[len(_ROW_FIELDS) : -1], strict=True))


def _evidence(rows: list[tuple], tail: tuple[str, ...]) -> list[dict]:
    """Whole messages from rows read with extra columns after _ROW_FIELDS (the Episode a
    message is read through, a score): one dict per message, in the order of its first row."""
    width = len(_ROW_FIELDS)
    extra: dict[tuple, tuple] = {}
    whole = []
    for row in rows:
        values = dict(zip(_ROW_FIELDS, row[:width], strict=True))
        key = (values["project_id"], values["conversation_key"], values["message_seq"])
        extra.setdefault(key, row[width:])
        whole.append(values)
    out = []
    for message in rebuild_messages(whole):
        key = (message["project_id"], message["conversation_key"], message["message_seq"])
        out.append({**message, **dict(zip(tail, extra[key], strict=True))})
    return out


def _row_values(row: Message) -> dict[str, Any]:
    """One row's insertable values (its vectors are written later, never here)."""
    values = row.model_dump(mode="json")
    return {
        name: _json(values[name])
        if name == "attachment" and values[name] is not None
        else values[name]
        for name in _ROW_FIELDS
    }


def insert_message_rows(cur: Any, rows: list[Message], schema: str = "") -> list[Message]:
    """Insert messages rows; every conversation's rows take the next chunk_seq values in the
    order given. `schema` prefixes the names when the caller's search_path does not name it.

    The caller holds the conversation's lock (acceptance does), so the seqs are not raced.
    """
    if not rows:
        return []
    table = f"{schema}.messages" if schema else "messages"
    last: dict[tuple[str, str], int] = {}
    out: list[Message] = []
    for row in rows:
        key = (row.project_id, row.conversation_key)
        if key not in last:
            cur.execute(
                f"""SELECT COALESCE(MAX(chunk_seq), 0) AS last FROM {table}
                    WHERE project_id = %s AND conversation_key = %s""",
                key,
            )
            found = cur.fetchone()
            # A dictionary cursor (Add) or a tuple cursor (storage).
            last[key] = found["last"] if isinstance(found, dict) else found[0]
        last[key] += 1
        values = {**_row_values(row), "chunk_seq": last[key]}
        columns = ", ".join(values)
        marks = ", ".join(["%s"] * len(values))
        cur.execute(f"INSERT INTO {table} ({columns}) VALUES ({marks})", tuple(values.values()))
        out.append(row.model_copy(update={"chunk_seq": last[key]}))
    return out


# A job fails for good at its third failure in one stage.
MAX_JOB_ATTEMPTS = 3
_JOB_FIELDS = tuple(AddJob.model_fields)


def _job_values(job: AddJob) -> tuple:
    """user_id, task_ids, drafts, organize_result, topic_ids of a job, as written."""
    return (
        job.user_id,
        list(job.task_ids),
        _json([d.model_dump(mode="json") for d in job.drafts]),
        _json(job.organize_result.model_dump(mode="json"))
        if job.organize_result is not None
        else None,
        list(job.topic_ids),
    )


def _json(value: Any) -> Any:
    from psycopg2.extras import Json

    return Json(value)


class PostgresProjectDB(BaseProjectDB):
    @require_python_package(
        import_name="psycopg2",
        install_command="pip install psycopg2-binary",
        install_link="https://pypi.org/project/psycopg2-binary/",
    )
    def __init__(self, config: PostgresProjectDBConfig):
        import psycopg2.pool

        self.config = config
        self.schema = config.schema_name
        self._ts_config = f"{self.schema}.zh"
        logger.info(
            f"Connecting project memory PostgreSQL: {config.host}:{config.port}/{config.db_name}"
            f" (schema {self.schema})"
        )
        self.pool = psycopg2.pool.ThreadedConnectionPool(
            minconn=config.minconn,
            maxconn=config.maxconn,
            host=config.host,
            port=config.port,
            user=config.user,
            password=config.password,
            dbname=config.db_name,
            connect_timeout=10,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=5,
        )
        # ThreadedConnectionPool.getconn() raises when maxconn is reached instead of
        # waiting; the semaphore makes a caller wait for a slot (as polardb does).
        self._semaphore = threading.BoundedSemaphore(config.maxconn)
        try:
            self._check_extensions()
            if config.auto_init:
                self._init_schema()
        except Exception:
            self.pool.closeall()
            raise

    # ---------- connection and init ----------
    def _acquire(self) -> Any:
        """A pooled connection, waiting for a slot up to connection_wait_timeout."""
        timeout = self.config.connection_wait_timeout
        if timeout > 0 and not self._semaphore.acquire(timeout=timeout):
            raise RuntimeError("Project DB connection pool busy")
        if timeout <= 0:
            self._semaphore.acquire()
        try:
            return self.pool.getconn()
        except BaseException:
            self._semaphore.release()
            raise

    def _release(self, conn: Any) -> None:
        try:
            # The pool discards connections that were lost, e.g. after a DB restart.
            self.pool.putconn(conn)
        finally:
            self._semaphore.release()

    @contextmanager
    def _tx(self) -> Generator[Any, None, None]:
        """One transaction per block: commit on success, rollback on error."""
        conn = self._acquire()
        try:
            with conn, conn.cursor() as cur:
                yield cur
        finally:
            self._release(conn)

    @contextmanager
    def _cursor(self, cur: Any) -> Generator[Any, None, None]:
        """The caller's transaction `cur` when given, else a transaction of its own.
        Statements run on the caller's connection: rows of cur not yet fetched are lost."""
        if cur is None:
            with self._tx() as cur:
                yield cur
        else:
            with tuple_cursor(cur) as cur:
                yield cur

    @contextmanager
    def transaction(
        self, timeout_ms: float | None = None, *, snapshot: bool = True
    ) -> Generator[Any, None, None]:
        conn = self._acquire()
        try:
            with conn, conn.cursor() as cur:
                if snapshot:  # one snapshot for every statement of the block
                    cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                if timeout_ms is not None:
                    cur.execute("SET LOCAL statement_timeout = %s", (f"{round(timeout_ms)}ms",))
                yield cur
        finally:
            self._release(conn)

    @contextmanager
    def savepoint(self, cur: Any, timeout_ms: float) -> Generator[None, None, None]:
        from psycopg2 import DataError, OperationalError

        with tuple_cursor(cur) as cur:
            cur.execute("SELECT current_setting('statement_timeout')")
            (previous,) = cur.fetchone()
            cur.execute("SAVEPOINT project_db_savepoint")
            cur.execute("SET LOCAL statement_timeout = %s", (f"{round(timeout_ms)}ms",))
            try:
                yield
            except (DataError, OperationalError) as e:
                cur.execute("ROLLBACK TO SAVEPOINT project_db_savepoint")
                raise QueryAbortedError(str(e)) from e
            finally:
                # RELEASE keeps a SET LOCAL made inside the savepoint: restore the timeout.
                cur.execute("RELEASE SAVEPOINT project_db_savepoint")
                cur.execute("SET LOCAL statement_timeout = %s", (previous,))

    def _check_extensions(self) -> None:
        required = required_extensions(self.config.text_search_parser)
        with self._tx() as cur:
            cur.execute("SELECT extname FROM pg_extension WHERE extname = ANY(%s)", (required,))
            installed = {row[0] for row in cur.fetchall()}
        missing = [name for name in required if name not in installed]
        if missing:
            raise ProjectDBError(
                f"PostgreSQL extensions not installed in database '{self.config.db_name}': "
                f"{missing}; run CREATE EXTENSION with a privileged account"
            )

    def _render_ddl(self) -> str:
        """Fill the placeholders of postgres_init.sql from the config."""
        return render_ddl(
            self.config.embedding_dimension,
            self.config.text_search_parser,
            schema=self.config.schema_name,
        )

    def _init_schema(self) -> None:
        ddl = self._render_ddl()
        with self._tx() as cur:
            cur.execute("SELECT pg_advisory_xact_lock(%s)", (_INIT_LOCK_KEY,))
            outcome = install_schema(cur, ddl, self.schema)
            migrated = migrate_schema(cur, schema=self.schema, created=outcome == "created")
        if outcome != "current":
            logger.info("Project memory schema %s %s", self.schema, outcome)
        if migrated:
            logger.info("Project memory schema %s migrated %s", self.schema, migrated)

    def close(self) -> None:
        self.pool.closeall()

    # ---------- spaces ----------
    _SPACE_COLS = "id, project_id, space_name, instructions, create_time, update_time, clear_time"
    # Add-only columns: read by get_space alone, so the hot paths never parse them.
    _SPACE_ADD_COLS = "resource_bindings, last_formation_time, formation_version"

    @staticmethod
    def _space(row: tuple) -> Space:
        names = ("id", "project_id", "space_name", "instructions", "create_time", "update_time",
                 "clear_time", "resource_bindings", "last_formation_time",
                 "formation_version")  # fmt: skip
        return Space.model_validate(dict(zip(names, row, strict=False)))

    def create_space(
        self,
        project_id: str,
        space_name: str,
        instructions: str | None = None,
    ) -> Space:
        space_id = str(uuid.uuid4())
        with self._tx() as cur:
            cur.execute(
                f"""INSERT INTO {self.schema}.spaces (id, project_id, space_name, instructions)
                    VALUES (%s, %s, %s, %s) RETURNING {self._SPACE_COLS}""",
                (space_id, project_id, space_name, instructions or None),
            )
            return self._space(cur.fetchone())

    def assert_spaces(self, space_ids: list[str]) -> list[Space]:
        ordered = list(dict.fromkeys(space_ids))
        if not ordered:
            return []
        with self._tx() as cur:
            cur.execute(
                f"SELECT {self._SPACE_COLS} FROM {self.schema}.spaces WHERE id = ANY(%s)",
                (ordered,),
            )
            found = {row[0]: self._space(row) for row in cur.fetchall()}
        missing = [space for space in ordered if space not in found]
        if missing:
            raise SpaceNotFoundError(f"Space not found: {missing}")
        return [found[space_id] for space_id in ordered]

    def update_space(
        self, space_id: str, space_name: str | None = None, instructions: str | None = None
    ) -> None:
        sets, params = ["update_time = now()"], []
        if space_name is not None:
            sets.append("space_name = %s")
            params.append(space_name)
        if instructions is not None:
            sets.append("instructions = %s")
            params.append(instructions or None)
        with self._tx() as cur:
            cur.execute(
                f"UPDATE {self.schema}.spaces SET {', '.join(sets)} WHERE id = %s",
                [*params, space_id],
            )

    def delete_space(self, space_id: str) -> None:
        # Topics, entries and Episodes go with it through ON DELETE CASCADE.
        with self._tx() as cur:
            if not self._lock_space(cur, space_id, exclusive=True):
                return
            self._lock_space_jobs(cur, space_id)
            cur.execute(f"DELETE FROM {self.schema}.spaces WHERE id = %s", (space_id,))

    def get_space(self, space_id: str) -> Space | None:
        with self._tx() as cur:
            cur.execute(
                f"SELECT {self._SPACE_COLS}, {self._SPACE_ADD_COLS} FROM {self.schema}.spaces "
                "WHERE id = %s",
                (space_id,),
            )
            row = cur.fetchone()
        return self._space(row) if row else None

    # ---------- topic and entry reads ----------
    def list_topics(
        self,
        space_id: str,
        filters: list[TopicFilter] | None = None,
        page: int = 1,
        size: int | None = 10,
        preview_size: int = 5,
        *,
        published_only: bool = False,
    ) -> Page[Topic]:
        params: list[Any] = [space_id]
        where = "t.space_id = %s" + filters_sql(filters, params, TOPIC_TIME_COLUMNS)
        if published_only:
            # A Topic S3 created only as a plan is not published until S4 commits its entries
            # (mark_topics writes committed_at at commit time). List shows published memory.
            where += " AND t.extra->>'committed_at' IS NOT NULL"
        with self._tx() as cur:
            cur.execute(f"SELECT count(*) FROM {self.schema}.topics t WHERE {where}", params)
            total = cur.fetchone()[0]
            cur.execute(
                f"""SELECT {_TOPIC_COLS} FROM {self.schema}.topics t
                    WHERE {where} ORDER BY {TOPIC_ORDER} LIMIT %s OFFSET %s""",
                # LIMIT NULL is no limit
                [*params, size, (page - 1) * size if size is not None else 0],
            )
            topics = {row[0]: topic_from_row(row) for row in cur.fetchall()}
            if topics and preview_size > 0:
                # The latest modified entries per type, newest first (timeline too).
                cur.execute(
                    # An entry may belong to several Topics: fan it out once per Topic so the
                    # newest N are picked per Topic, then append it to each Topic of the page.
                    f"""SELECT {_ENTRY_COLS} FROM (
                            SELECT e.*, owned.topic_id AS owner_topic_id,
                                   row_number() OVER (
                                       PARTITION BY owned.topic_id, e.entry_type
                                       ORDER BY {RECENT_ORDER}
                                   ) AS rn
                            FROM {self.schema}.project_entries e
                            CROSS JOIN LATERAL unnest(e.topic_ids) AS owned(topic_id)
                            WHERE owned.topic_id = ANY(%s) AND e.status = %s) e
                        WHERE e.rn <= %s
                        ORDER BY e.owner_topic_id, e.entry_type, e.rn""",
                    (list(topics), int(EntryStatus.ACTIVE), preview_size),
                )
                attach_entries(
                    topics, entries_from_rows(cur, cur.fetchall(), False, schema=self.schema)
                )
        return Page[Topic](items=list(topics.values()), total=total, page=page, size=size)

    def list_entries(
        self,
        topic_id: str,
        entry_type: Literal["decision", "experience", "timeline"],
        filters: list[TopicFilter] | None = None,
        page: int = 1,
        size: int = 10,
    ) -> Page[AnyEntry]:
        params: list[Any] = [topic_id, entry_type, int(EntryStatus.ACTIVE)]
        where = "%s = ANY(e.topic_ids) AND e.entry_type = %s AND e.status = %s"
        where += filters_sql(filters, params, ENTRY_TIME_COLUMNS)
        with self._tx() as cur:
            cur.execute(
                f"SELECT count(*) FROM {self.schema}.project_entries e WHERE {where}", params
            )
            total = cur.fetchone()[0]
            cur.execute(
                f"""SELECT {_ENTRY_COLS} FROM {self.schema}.project_entries e WHERE {where}
                    ORDER BY {RECENT_ORDER} LIMIT %s OFFSET %s""",
                [*params, size, (page - 1) * size],
            )
            items = entries_from_rows(cur, cur.fetchall(), with_children=True, schema=self.schema)
        return Page[AnyEntry](items=items, total=total, page=page, size=size)

    def _topics_by_id(self, cur: Any, topic_ids: list[str], with_entries: bool) -> dict:
        cur.execute(
            f"""SELECT {_TOPIC_COLS} FROM {self.schema}.topics t
                WHERE t.id = ANY(%s)""",
            (list(topic_ids),),
        )
        topics = {row[0]: topic_from_row(row) for row in cur.fetchall()}
        if topics and with_entries:
            cur.execute(
                f"""SELECT {_ENTRY_COLS} FROM {self.schema}.project_entries e
                    WHERE e.topic_ids && %s AND e.status = %s ORDER BY e.chat_time, e.id""",
                (list(topics), int(EntryStatus.ACTIVE)),
            )
            attach_entries(
                topics,
                entries_from_rows(cur, cur.fetchall(), with_children=True, schema=self.schema),
            )
        return topics

    def get_topics_detail(
        self, cur: Any | None, topic_ids: list[str], with_entries: bool = True
    ) -> list[Topic]:
        if not topic_ids:
            return []
        with self._cursor(cur) as cur:
            topics = self._topics_by_id(cur, topic_ids, with_entries)
        return [topics[i] for i in dict.fromkeys(topic_ids) if i in topics]

    def _entry_visible(self, alias: str) -> str:
        # Earlier Space clears could leave rows with no Topic. Check storage time,
        # since a later Add may legitimately replay a message from before the clear.
        return f"""(cardinality({alias}.topic_ids) > 0 OR NOT EXISTS (
            SELECT 1 FROM {self.schema}.spaces s WHERE s.id = {alias}.space_id
              AND s.clear_time >= {alias}.create_time))"""

    def get_entry(self, entry_id: str) -> AnyEntry | None:
        with self._tx() as cur:
            # A child row id resolves to its decision in the same statement.
            cur.execute(
                f"""SELECT {_ENTRY_COLS} FROM {self.schema}.project_entries e
                    WHERE e.id = (SELECT COALESCE(c.parent_decision_id, c.id)
                                  FROM {self.schema}.project_entries c
                                  WHERE c.id = %s
                                    AND (c.status = %s OR c.parent_decision_id IS NOT NULL))
                      AND {self._entry_visible("e")}""",
                (entry_id, int(EntryStatus.ACTIVE)),
            )
            rows = cur.fetchall()
            if not rows and entry_id.startswith("decision_"):
                # Formation can fold a previously public, unfiled Decision into another
                # conclusion. Direct IDs and child rows always take precedence.
                cur.execute(
                    f"""SELECT {_ENTRY_COLS} FROM {self.schema}.project_entries e
                        WHERE e.entry_type = 'decision' AND e.status = %s
                          AND e.extra->'merged_decision_ids' ? %s
                          AND {self._entry_visible("e")}
                        ORDER BY e.id LIMIT 1""",
                    (int(EntryStatus.ACTIVE), entry_id),
                )
                rows = cur.fetchall()
            if not rows:
                return None
            (entry,) = entries_from_rows(cur, rows, with_children=True, schema=self.schema)
        return entry

    # ---------- topic writes ----------
    def apply_changes(self, cur: Any | None, change_set: TopicChangeSet) -> list[TopicChangeResult]:
        with self._cursor(cur) as cur:
            return write_change_set(cur, change_set, schema=self.schema)

    def update_decision(
        self,
        decision_id: str,
        expected_update_time: datetime,
        content: str,
        embedding: list[float] | None = None,
    ) -> None:
        if expected_update_time.tzinfo is None:
            raise ValueError("expected_update_time must be timezone-aware")
        with self._tx() as cur:
            # The conflicts go only when the decision was updated.
            cur.execute(
                f"""WITH updated AS (
                        UPDATE {self.schema}.project_entries SET content = %s,
                            embedding = %s::vector, version = version + 1,
                            update_time = clock_timestamp()
                        WHERE id = %s AND entry_type = 'decision' AND status = %s
                          AND update_time = %s
                        RETURNING id, topic_ids),
                    conflicts AS (
                        DELETE FROM {self.schema}.project_entries c USING updated
                        WHERE c.parent_decision_id = updated.id AND c.status = %s)
                    SELECT topic_ids FROM updated""",
                (content, embedding, decision_id, int(EntryStatus.ACTIVE), expected_update_time,
                 int(EntryStatus.CONFLICT)),
            )  # fmt: skip
            row = cur.fetchone()
            if row is None:
                raise UpdateConflictError(
                    f"Decision {decision_id} changed since {expected_update_time.isoformat()}"
                )
            refresh_topic_ranks(cur, list(row[0] or []), self.schema)  # its open conflicts are gone

    def delete_topics(self, topic_ids: list[str]) -> None:
        if not topic_ids:
            return
        with self._tx() as cur:
            # An entry or Episode can belong to several Topics: a deleted Topic is taken out of
            # the array, and a row left with no Topic is removed (children follow their decision).
            forget_topics(cur, list(topic_ids), self.schema)
            cur.execute(f"DELETE FROM {self.schema}.topics WHERE id = ANY(%s)", (list(topic_ids),))

    def clear_space(self, space_id: str) -> None:
        with self._tx() as cur:
            # FOR UPDATE waits for in-flight write_change_set (FOR KEY SHARE) and Add
            # acceptance (FOR SHARE) on this space.
            if not self._lock_space(cur, space_id, exclusive=True):
                raise SpaceNotFoundError(f"Space not found: {space_id}")
            self._lock_space_jobs(cur, space_id)
            # clock_timestamp(), not now(): stamp the moment the clear takes effect, after
            # waiting for in-flight write-backs, so tasks accepted before it are rejected.
            # A new Formation round starts from scratch.
            cur.execute(
                f"""UPDATE {self.schema}.spaces SET clear_time = clock_timestamp(),
                        last_formation_time = NULL, formation_version = formation_version + 1
                    WHERE id = %s""",
                (space_id,),
            )
            # A whole Space clear includes unfiled entries, which have no Topic to forget.
            cur.execute(
                f"DELETE FROM {self.schema}.project_entries WHERE space_id = %s", (space_id,)
            )
            cur.execute(f"DELETE FROM {self.schema}.topics WHERE space_id = %s", (space_id,))
            # add_jobs, including its events, cascades with the Episodes; messages and Turns
            # belong to the project and may be shared with other spaces, so they stay.
            cur.execute(f"DELETE FROM {self.schema}.episodes WHERE space_id = %s", (space_id,))

    def _lock_space(self, cur: Any, space_id: str, *, exclusive: bool = False) -> bool:
        """Acquire the Space gate used before job and Episode rows."""
        mode = "UPDATE" if exclusive else "KEY SHARE"
        cur.execute(f"SELECT 1 FROM {self.schema}.spaces WHERE id = %s FOR {mode}", (space_id,))
        return cur.fetchone() is not None

    def _lock_space_jobs(self, cur: Any, space_id: str) -> None:
        cur.execute(
            f"""SELECT j.episode_id FROM {self.schema}.episodes e
                JOIN {self.schema}.add_jobs j ON j.episode_id = e.id
                WHERE e.space_id = %s ORDER BY j.episode_id FOR UPDATE OF j""",
            (space_id,),
        )

    # ---------- search ----------
    @staticmethod
    def _topic_scope(
        space_ids: list[str],
        filters: list[TopicFilter] | None,
    ) -> tuple[str, list[Any]]:
        """Restrict Topics to the requested spaces and time filters."""
        params: list[Any] = [list(space_ids)]
        where = "t.space_id = ANY(%s)"
        where += filters_sql(filters, params, TOPIC_TIME_COLUMNS)
        return where, params

    def _entry_scope(
        self,
        alias: str,
        space_ids: list[str],
        filters: list[TopicFilter] | None,
    ) -> tuple[str, str, list[Any]]:
        """Apply the time window to the entry returned for the match."""
        joins, where, params = "", f"{alias}.space_id = ANY(%s)", [list(space_ids)]
        where += " AND " + self._entry_visible(alias)
        if filters:
            # A history or conflict hit is returned as its parent decision.
            joins = (
                f" JOIN {self.schema}.project_entries e"
                f" ON e.id = COALESCE({alias}.parent_decision_id, {alias}.id)"
            )
            where += filters_sql(filters, params, ENTRY_TIME_COLUMNS)
        return joins, where, params

    # TODO(perf): the vector searches order by distance plus tie-breakers (ids), so the HNSW
    # indexes are never used: each one scans and sorts every row with a vector, across all
    # projects. Dropping the tie-breakers would use the index, but HNSW filters after taking
    # ~ef_search neighbours, so a small space could get fewer than top_k rows (or none).
    # Revisit together with timeouts (e.g. pgvector iterative scans).
    def _search_topics(
        self,
        cur: Any | None,
        space_ids: list[str],
        query: str | list[float],
        filters: list[TopicFilter] | None,
        top_k: int,
        conversation_id: str | None,
    ) -> list[SearchHit]:
        semantic = not isinstance(query, str)
        if semantic:
            measure, measure_params = "t.embedding <=> %s::vector", [_vector_text(query)]
            terms, terms_params = "", []
            match, order = "t.embedding IS NOT NULL", "ASC"
        else:
            measure, measure_params = "ts_rank_cd(t.search_tsv, q.value)", []
            terms = f" CROSS JOIN (SELECT {_ANY_TERMS}) AS q(value)"
            terms_params = [self._ts_config, query]
            match, order = "t.search_tsv @@ q.value", "DESC"
        where, params = self._topic_scope(space_ids, filters)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_TOPIC_COLS}, {measure} AS measure,
                        %s = ANY(t.conversation_ids) AS in_conversation
                    FROM {self.schema}.topics t{terms}
                    WHERE {where} AND {match}
                    ORDER BY measure {order}, in_conversation DESC NULLS LAST, t.id, t.space_id
                    LIMIT %s""",
                [*measure_params, conversation_id, *terms_params, *params, top_k],
            )
            rows = cur.fetchall()
        return [
            SearchHit(
                topic=topic_from_row(row[:-2]),
                score=1 - row[-2] if semantic else row[-2],
                in_conversation=bool(row[-1]),
            )
            for row in rows
        ]

    def search_topics_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_vec: list[float],
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        conversation_id: str | None = None,
    ) -> list[SearchHit]:
        if not space_ids or top_k <= 0:
            return []
        return self._search_topics(cur, space_ids, query_vec, filters, top_k, conversation_id)

    def search_topics_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_text: str,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        conversation_id: str | None = None,
    ) -> list[SearchHit]:
        text = query_text.strip()
        if not space_ids or not text or top_k <= 0:
            return []
        return self._search_topics(cur, space_ids, text, filters, top_k, conversation_id)

    def _search_entries(
        self,
        cur: Any | None,
        query: str | list[float],
        space_ids: list[str],
        filters: list[TopicFilter] | None,
        top_k: int | None,
        per_topic: int,
        topic_ids: list[str] | None,
        entry_types: list[str] | None,
        conversation_id: str | None,
    ) -> list[EntryHit]:
        """The entry stage of retrieval: ACTIVE entries and decision child rows in the scope
        (and topic_ids when given), a child folded into its decision, the best measure per
        (topic, entry), at most per_topic entries per topic; ties put the topics of
        conversation_id first; at most top_k (None: all). Scores are ts_rank_cd, or
        1 - cosine distance."""
        semantic = not isinstance(query, str)
        if semantic:
            measure, measure_params = "x.embedding <=> %s::vector", [_vector_text(query)]
            terms, terms_params = "", []
            condition, order = "x.embedding IS NOT NULL", "ASC"
        else:
            measure, measure_params = "ts_rank_cd(x.search_tsv, q.value)", []
            terms = f" CROSS JOIN (SELECT {_ANY_TERMS}) AS q(value)"
            terms_params = [self._ts_config, query]
            condition, order = "x.search_tsv @@ q.value", "DESC"
        joins, where, scope_params = self._entry_scope("x", space_ids, filters)
        if topic_ids is not None:
            # An entry may belong to several Topics: any of the requested ones qualifies.
            where += " AND x.topic_ids && %s"
            scope_params.append(list(topic_ids))
        if entry_types is not None:
            where += " AND x.entry_type = ANY(%s)"
            scope_params.append(list(entry_types))
        # One row per (entry, Topic it belongs to), so an entry filed under two Topics is ranked
        # in both and a Topic's per_topic budget counts it as its own. An entry not filed into
        # any Topic yet (a staged Episode's commit) ranks under one synthetic key per Space.
        matches = f"""SELECT COALESCE(x.parent_decision_id, x.id) AS id, x.space_id,
                COALESCE(owned.topic_id, 'unfiled:' || x.space_id) AS topic_id,
                {measure} AS measure
            FROM {self.schema}.project_entries x
            LEFT JOIN LATERAL unnest(x.topic_ids) AS owned(topic_id) ON true{joins}{terms}
            WHERE (x.status = {int(EntryStatus.ACTIVE)} OR x.parent_decision_id IS NOT NULL)
              AND {where} AND {condition}"""
        best = f"""SELECT DISTINCT ON (topic_id, id) * FROM ({matches}) matches
            ORDER BY topic_id, id, measure {order}"""
        # Same tie-break as the topic stage, also without a conversation: NULL = ANY(ids) is
        # FALSE for a topic without conversations and NULL otherwise, so those topics come first.
        current = f""" (SELECT %s = ANY(t.conversation_ids) FROM {self.schema}.topics t
            WHERE t.id = ranked.topic_id) DESC NULLS LAST,"""
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT topic_id, id, measure FROM (
                        SELECT scored.*, row_number() OVER (
                            PARTITION BY topic_id ORDER BY measure {order}, id) AS position
                        FROM ({best}) scored) ranked
                    WHERE position <= %s
                    ORDER BY measure {order},{current} id, space_id LIMIT %s""",
                [
                    *measure_params,
                    *terms_params,
                    *scope_params,
                    per_topic,
                    conversation_id,
                    top_k,
                ],  # fmt: skip
            )
            rows = cur.fetchall()
            # TODO(perf): each lane loads its entries (with children) in full; an entry hit by
            # both lanes loads twice, and vector hits under the caller's threshold are loaded
            # only to be dropped. The SQL store loaded the final hits once.
            entries = load_entries_by_id(cur, [row[1] for row in rows], self.schema)
        return [
            EntryHit(
                entry=entries[entry_id],
                score=1 - measure if semantic else measure,
                topic_id=None if topic_id.startswith("unfiled:") else topic_id,
            )
            for topic_id, entry_id, measure in rows
            if entry_id in entries
        ]

    @staticmethod
    def _no_entries(
        space_ids: list[str],
        top_k: int | None,
        per_topic: int,
        topic_ids: list[str] | None,
        entry_types: list[str] | None,
    ) -> bool:
        return (
            not space_ids
            or per_topic <= 0
            or (top_k is not None and top_k <= 0)
            or (topic_ids is not None and not topic_ids)
            or (entry_types is not None and not entry_types)
        )

    def search_entries_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_vec: list[float],
        *,
        filters: list[TopicFilter] | None = None,
        top_k: int | None = None,
        per_topic: int = 6,
        topic_ids: list[str] | None = None,
        entry_types: list[str] | None = None,
        conversation_id: str | None = None,
    ) -> list[EntryHit]:
        if self._no_entries(space_ids, top_k, per_topic, topic_ids, entry_types):
            return []
        return self._search_entries(
            cur, query_vec, space_ids, filters, top_k, per_topic, topic_ids,
            entry_types, conversation_id,
        )  # fmt: skip

    def search_entries_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_text: str,
        *,
        filters: list[TopicFilter] | None = None,
        top_k: int | None = None,
        per_topic: int = 6,
        topic_ids: list[str] | None = None,
        entry_types: list[str] | None = None,
        conversation_id: str | None = None,
    ) -> list[EntryHit]:
        text = query_text.strip()
        if not text or self._no_entries(space_ids, top_k, per_topic, topic_ids, entry_types):
            return []
        return self._search_entries(
            cur, text, space_ids, filters, top_k, per_topic, topic_ids, entry_types,
            conversation_id,
        )  # fmt: skip

    # ---------- retrieval reads: Episodes, messages, Turns ----------
    # A message or Turn is read through the first Episode visible in the given spaces, ordered
    # by space id and Episode id. clear_space deletes a space's Episodes, so no
    # Episode from before a clear is left to hide.
    def _visible(self, space_ids: list[str] | None) -> tuple[str, list[Any]]:
        """Conditions on an Episode `e` joined with its space `s`."""
        where = "TRUE"
        params: list[Any] = []
        if space_ids is not None:
            where += " AND e.space_id = ANY(%s)"
            params.append(list(space_ids))
        return where, params

    def _covering_episode(self, alias: str, space_ids: list[str] | None) -> tuple[str, list[Any]]:
        """LATERAL join on `e`: the first visible Episode of the same project and conversation
        whose message range covers row `m` (its message_seq)."""
        visible, params = self._visible(space_ids)
        return (
            f"""JOIN LATERAL (
                SELECT e.id, e.space_id, e.topic_ids
                FROM {self.schema}.episodes e JOIN {self.schema}.spaces s ON s.id = e.space_id
                WHERE s.project_id = {alias}.project_id
                  AND e.conversation_key = {alias}.conversation_key
                  AND {alias}.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
                  AND {visible}
                ORDER BY e.space_id, e.id LIMIT 1) e ON true""",
            params,
        )

    def _search_episodes(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query: str | list[float],
        top_k: int,
        filters: list[TopicFilter] | None,
    ) -> list[EpisodeHit]:
        semantic = not isinstance(query, str)
        if semantic:
            measure, terms, head = "e.embedding <=> %s::vector", "", [_vector_text(query)]
            match, order = "e.embedding IS NOT NULL", "ASC"
        else:
            measure, head = "ts_rank_cd(e.search_tsv, q.value)", [self._ts_config, query]
            terms = f" CROSS JOIN (SELECT {_ANY_TERMS}) AS q(value)"
            match, order = "e.search_tsv @@ q.value", "DESC"
        visible, params = self._visible(space_ids)
        time_clause = filters_sql(
            filters,
            params,
            {
                "create_time": "e.create_time",
                "update_time": "GREATEST(e.create_time, e.last_chat_time)",
            },
        )
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_EPISODE_COLS}, {measure} AS measure
                    FROM {self.schema}.episodes e
                    JOIN {self.schema}.spaces s ON s.id = e.space_id{terms}
                    WHERE e.episode_summary <> '' AND {match} AND {visible}{time_clause}
                    ORDER BY measure {order}, e.id, e.space_id LIMIT %s""",
                [*head, *params, top_k],
            )
            rows = cur.fetchall()
        return [
            EpisodeHit(episode=_episode(row[:-1]), score=1 - row[-1] if semantic else row[-1])
            for row in rows
        ]

    def search_episodes_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_text: str,
        top_k: int = 20,
        *,
        filters: list[TopicFilter] | None = None,
    ) -> list[EpisodeHit]:
        if not query_text.strip() or top_k <= 0:
            return []
        return self._search_episodes(cur, space_ids, query_text, top_k, filters)

    def search_episodes_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_vec: list[float],
        top_k: int = 20,
        *,
        filters: list[TopicFilter] | None = None,
    ) -> list[EpisodeHit]:
        if top_k <= 0:
            return []
        return self._search_episodes(cur, space_ids, query_vec, top_k, filters)

    def search_message_rows_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_text: str,
        top_k: int = 20,
        *,
        filters: list[TopicFilter] | None = None,
    ) -> list[MessageRowHit]:
        """Rows matching any query term, each through one visible Episode."""
        if not query_text.strip() or top_k <= 0:
            return []
        if space_ids is not None and not space_ids:
            return []
        covering, params = self._covering_episode("m", space_ids)
        time_clause = filters_sql(filters, params, MESSAGE_TIME_COLUMNS)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_HIT_COLS}, ts_rank_cd(m.search_tsv, q.value) AS measure
                    FROM {self.schema}.messages m
                    CROSS JOIN (SELECT {_ANY_TERMS}) AS q(value)
                    {covering}
                    WHERE m.search_tsv @@ q.value{time_clause}
                    ORDER BY measure DESC, m.conversation_key, m.chunk_seq
                    LIMIT %s""",
                [self._ts_config, query_text, *params, top_k],
            )
            rows = cur.fetchall()
        return [_hit(row) for row in rows]

    def search_message_rows_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_vec: list[float],
        top_k: int = 20,
        *,
        filters: list[TopicFilter] | None = None,
    ) -> list[MessageRowHit]:
        """Rows with a vector, each through one visible Episode, nearest first."""
        if top_k <= 0:
            return []
        if space_ids is not None and not space_ids:
            return []
        covering, params = self._covering_episode("m", space_ids)
        time_clause = filters_sql(filters, params, MESSAGE_TIME_COLUMNS)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_HIT_COLS}, 1 - (m.embedding <=> %s::vector) AS measure
                    FROM {self.schema}.messages m {covering}
                    WHERE m.embedding IS NOT NULL{time_clause}
                    ORDER BY m.embedding <=> %s::vector, m.conversation_key, m.chunk_seq
                    LIMIT %s""",
                [_vector_text(query_vec), *params, _vector_text(query_vec), top_k],
            )
            rows = cur.fetchall()
        return [_hit(row) for row in rows]

    def search_turns_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_vec: list[float],
        top_k: int = 20,
        *,
        filters: list[TopicFilter] | None = None,
    ) -> list[MessageRowHit]:
        """Turns with a vector, nearest first, one hit per turn_seq (its best row)."""
        if top_k <= 0:
            return []
        if space_ids is not None and not space_ids:
            return []
        covering, params = self._covering_episode("m", space_ids)
        time_clause = filters_sql(filters, params, MESSAGE_TIME_COLUMNS)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""WITH hit AS (
                        SELECT DISTINCT ON (m.project_id, m.conversation_key, m.turn_seq)
                               {_HIT_COLS}, 1 - (m.turn_embedding <=> %s::vector) AS measure
                        FROM {self.schema}.messages m {covering}
                        WHERE m.turn_embedding IS NOT NULL{time_clause}
                        ORDER BY m.project_id, m.conversation_key, m.turn_seq,
                                 m.turn_embedding <=> %s::vector, m.message_seq, m.chunk_seq)
                    SELECT * FROM hit ORDER BY measure DESC, conversation_key, turn_seq
                    LIMIT %s""",
                [_vector_text(query_vec), *params, _vector_text(query_vec), top_k],
            )
            rows = cur.fetchall()
        return [_hit(row) for row in rows]

    # Thin reads of whole messages for retrieval (their interface predates the rows layout):
    # the visible rows of a message are joined back into it; a message's rows share its
    # message_seq, so they are read through the same Episode.
    def search_messages_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_text: str,
        top_k: int = 20,
    ) -> list[MessageHit]:
        if not query_text.strip() or top_k <= 0:
            return []
        covering, params = self._covering_episode("m", space_ids)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""WITH hit AS (
                        SELECT m.project_id, m.conversation_key, m.message_seq, m.message_id,
                               e.space_id, e.id AS episode_id, e.topic_ids,
                               max(ts_rank_cd(m.search_tsv, q.value)) AS measure
                        FROM {self.schema}.messages m
                        CROSS JOIN (SELECT {_ANY_TERMS}) AS q(value)
                        {covering}
                        WHERE m.search_tsv @@ q.value
                        GROUP BY 1, 2, 3, 4, 5, 6, 7
                        ORDER BY measure DESC, m.message_id, e.space_id, m.conversation_key
                        LIMIT %s)
                    SELECT {_ROW_COLS}, hit.space_id, hit.episode_id, hit.topic_ids, hit.measure
                    FROM hit JOIN {self.schema}.messages m
                      ON (m.project_id, m.conversation_key, m.message_seq) =
                         (hit.project_id, hit.conversation_key, hit.message_seq)
                    ORDER BY hit.measure DESC, hit.message_id, hit.space_id,
                             hit.conversation_key, m.chunk_seq""",
                [self._ts_config, query_text, *params, top_k],
            )
            rows = cur.fetchall()
        return [
            MessageHit.model_validate(m)
            for m in _evidence(rows, ("space_id", "episode_id", "topic_ids", "score"))
        ]

    def get_messages_by_ids(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        pairs: list[tuple[str, str]],
    ) -> list[EvidenceMessage]:
        if not pairs:
            return []
        visible, params = self._visible(space_ids)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_ROW_COLS}, e.space_id, e.id, e.topic_ids, hit.n
                    FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY
                        AS hit(episode_id, message_id, n)
                    JOIN {self.schema}.episodes e ON e.id = hit.episode_id
                    JOIN {self.schema}.spaces s ON s.id = e.space_id
                    JOIN {self.schema}.messages m ON m.project_id = s.project_id
                        AND m.conversation_key = e.conversation_key
                        AND m.message_id = hit.message_id
                        AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
                    WHERE {visible}
                    ORDER BY hit.n, m.message_seq, m.chunk_seq""",
                [[p[0] for p in pairs], [p[1] for p in pairs], *params],
            )
            rows = cur.fetchall()
        return [
            EvidenceMessage.model_validate(m)
            for m in _evidence(rows, ("space_id", "episode_id", "topic_ids", "n"))
        ]

    def find_message(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[EvidenceMessage]:
        """A message id repeats when it was delivered twice: each (space, conversation)
        reads its latest occurrence."""
        visible, params = self._visible(space_ids)
        if conversation_key is not None:
            visible += " AND m.conversation_key = %s"
            params.append(conversation_key)
        with self._tx() as cur:
            cur.execute(
                f"""WITH hit AS (
                        SELECT DISTINCT ON (e.space_id, m.conversation_key)
                               m.project_id, m.conversation_key, m.message_seq,
                               e.space_id, e.id AS episode_id, e.topic_ids
                        FROM {self.schema}.messages m
                        JOIN {self.schema}.episodes e
                            ON e.conversation_key = m.conversation_key
                            AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
                        JOIN {self.schema}.spaces s
                            ON s.id = e.space_id AND s.project_id = m.project_id
                        WHERE m.message_id = %s AND {visible}
                        ORDER BY e.space_id, m.conversation_key, m.message_seq DESC
                        LIMIT 2)
                    SELECT {_ROW_COLS}, hit.space_id, hit.episode_id, hit.topic_ids
                    FROM hit JOIN {self.schema}.messages m
                      ON (m.project_id, m.conversation_key, m.message_seq) =
                         (hit.project_id, hit.conversation_key, hit.message_seq)
                    ORDER BY hit.space_id, hit.conversation_key, m.chunk_seq""",
                [memory_id, *params],
            )
            rows = cur.fetchall()
        return [
            EvidenceMessage.model_validate(m)
            for m in _evidence(rows, ("space_id", "episode_id", "topic_ids"))
        ]

    def list_conversation_messages(
        self,
        conversation_key: str,
        space_ids: list[str] | None,
        limit: int | None,
    ) -> list[ConversationMessage]:
        visible, params = self._visible(space_ids)
        covered = f"""SELECT 1 FROM {self.schema}.episodes e
            JOIN {self.schema}.spaces s ON s.id = e.space_id
            WHERE s.project_id = m.project_id AND e.conversation_key = m.conversation_key
              AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end AND {visible}"""
        with self._tx() as cur:
            # One statement: the number of projects the visible messages belong to, and the
            # rows of the page of messages; a single row of NULLs when the page is empty.
            cur.execute(
                f"""WITH visible AS (
                        SELECT DISTINCT m.project_id, m.conversation_key, m.message_seq
                        FROM {self.schema}.messages m
                        WHERE m.conversation_key = %s AND EXISTS ({covered})),
                    page AS (
                        SELECT * FROM visible ORDER BY message_seq DESC LIMIT %s)
                    SELECT n.projects, {_ROW_COLS}
                    FROM (SELECT count(DISTINCT project_id) AS projects FROM visible) n
                    LEFT JOIN page ON true
                    LEFT JOIN {self.schema}.messages m
                      ON (m.project_id, m.conversation_key, m.message_seq) =
                         (page.project_id, page.conversation_key, page.message_seq)
                    ORDER BY m.message_seq, m.chunk_seq""",
                [conversation_key, *params, limit],
            )
            rows = cur.fetchall()
        if rows[0][0] > 1:
            raise AmbiguousConversationError(
                f"Conversation {conversation_key} is visible in more than one project"
            )
        return [
            ConversationMessage.model_validate(m)
            for m in _evidence([row[1:] for row in rows if row[1] is not None], ())
        ]

    def find_episode(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[Episode]:
        visible, params = self._visible(space_ids)
        if conversation_key is not None:
            visible += " AND e.conversation_key = %s"
            params.append(conversation_key)
        with self._tx() as cur:
            cur.execute(
                f"""SELECT {_EPISODE_COLS}
                    FROM {self.schema}.episodes e JOIN {self.schema}.spaces s ON s.id = e.space_id
                    WHERE e.id = %s AND e.episode_summary <> '' AND {visible}""",
                [memory_id, *params],
            )
            return [_episode(row) for row in cur.fetchall()]

    # ---------- Add: Episodes, messages, Turns ----------
    def get_episodes(self, episode_ids: list[str]) -> list[Episode]:
        if not episode_ids:
            return []
        with self._tx() as cur:
            cur.execute(
                f"SELECT {_EPISODE_COLS} FROM {self.schema}.episodes e WHERE e.id = ANY(%s)",
                (list(episode_ids),),
            )
            found = {row[0]: _episode(row) for row in cur.fetchall()}
        return [found[i] for i in dict.fromkeys(episode_ids) if i in found]

    def list_episode_messages(self, episode_id: str) -> list[SourceMessage]:
        """The Episode's messages, rebuilt whole from the rows of their fields."""
        with self._tx() as cur:
            cur.execute(
                f"""SELECT {_ROW_COLS}
                    FROM {self.schema}.episodes e
                    JOIN {self.schema}.spaces s ON s.id = e.space_id
                    JOIN {self.schema}.messages m ON m.project_id = s.project_id
                        AND m.conversation_key = e.conversation_key
                        AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
                    WHERE e.id = %s ORDER BY m.message_seq, m.chunk_seq""",
                (episode_id,),
            )
            rows = [dict(zip(_ROW_FIELDS, row, strict=True)) for row in cur.fetchall()]
        return [SourceMessage.model_validate(m) for m in rebuild_messages(rows)]

    def update_episode(
        self,
        cur: Any | None,
        episode_id: str,
        summary: str | None,
        embedding: list[float] | None,
    ) -> None:
        with self._cursor(cur) as cur:
            cur.execute(
                f"""UPDATE {self.schema}.episodes SET episode_summary = %s, embedding = %s::vector
                    WHERE id = %s""",
                (summary, _vector_text(embedding) if embedding is not None else None, episode_id),
            )

    # ---------- Add: message rows and their vectors ----------
    def insert_messages(self, cur: Any | None, rows: list[Message]) -> list[Message]:
        with self._cursor(cur) as cur:
            for key in sorted({(row.project_id, row.conversation_key) for row in rows}):
                self._lock_add_conversation(cur, key)
            return insert_message_rows(cur, rows, self.schema)

    def list_pending_message_vectors(
        self, limit: int = 100, max_attempts: int = 3
    ) -> list[Message]:
        """Rows waiting for their own vector: pending, or failed fewer than max_attempts times;
        least recently updated first. Skipped rows never get one."""
        with self._tx() as cur:
            cur.execute(
                f"""SELECT {_ROW_COLS} FROM {self.schema}.messages m
                    WHERE m.embed_status IN ('pending', 'failed') AND m.embed_attempt < %s
                    ORDER BY m.update_time, m.id LIMIT %s""",
                (max_attempts, limit),
            )
            return [_row(row) for row in cur.fetchall()]

    def set_message_vectors(self, cur: Any | None, results: dict[str, list[float] | None]) -> None:
        """Record one row-vector attempt per row id: a vector marks it done, None failed."""
        if not results:
            return
        with self._cursor(cur) as cur:
            for row_id, vector in results.items():
                cur.execute(
                    f"""UPDATE {self.schema}.messages
                        SET embedding = %s::vector, embed_status = %s,
                            embed_attempt = embed_attempt + 1, update_time = clock_timestamp()
                        WHERE id = %s AND embed_status IN ('pending', 'failed')""",
                    (
                        _vector_text(vector) if vector is not None else None,
                        "done" if vector is not None else "failed",
                        row_id,
                    ),
                )

    def list_pending_turns(
        self, limit: int = 100, max_attempts: int = 3
    ) -> list[tuple[str, str, int]]:
        """Turns waiting for a turn vector: (project_id, conversation_key, turn_seq), least
        recently updated first."""
        with self._tx() as cur:
            cur.execute(
                f"""SELECT m.project_id, m.conversation_key, m.turn_seq
                    FROM {self.schema}.messages m
                    WHERE m.turn_embed_status IN ('pending', 'failed')
                      AND m.turn_embed_attempt < %s
                    GROUP BY m.project_id, m.conversation_key, m.turn_seq
                    ORDER BY min(m.update_time), m.project_id, m.conversation_key, m.turn_seq
                    LIMIT %s""",
                (max_attempts, limit),
            )
            return [(row[0], row[1], row[2]) for row in cur.fetchall()]

    def set_turn_vectors(
        self,
        cur: Any | None,
        results: dict[tuple[str, str, int], list[float] | None],
        max_attempts: int = 3,
    ) -> None:
        """Write one turn vector to every row of the turn (one attempt per row)."""
        if not results:
            return
        with self._cursor(cur) as cur:
            for (project_id, conversation_key, turn_seq), vector in results.items():
                cur.execute(
                    f"""UPDATE {self.schema}.messages
                        SET turn_embedding = %s::vector, turn_embed_status = %s,
                            turn_embed_attempt = turn_embed_attempt + 1,
                            update_time = clock_timestamp()
                        WHERE project_id = %s AND conversation_key = %s AND turn_seq = %s
                          AND turn_embed_status IN ('pending', 'failed')
                          AND turn_embed_attempt < %s""",
                    (
                        _vector_text(vector) if vector is not None else None,
                        "done" if vector is not None else "failed",
                        project_id,
                        conversation_key,
                        turn_seq,
                        max_attempts,
                    ),
                )

    def list_turn_messages(
        self, project_id: str, conversation_key: str, turn_seq: int
    ) -> list[SourceMessage]:
        """The messages of one turn, rebuilt whole (the input of its vector)."""
        with self._tx() as cur:
            cur.execute(
                f"""SELECT {_ROW_COLS} FROM {self.schema}.messages m
                    WHERE m.project_id = %s AND m.conversation_key = %s AND m.turn_seq = %s
                    ORDER BY m.message_seq, m.chunk_seq""",
                (project_id, conversation_key, turn_seq),
            )
            rows = [dict(zip(_ROW_FIELDS, row, strict=True)) for row in cur.fetchall()]
        return [SourceMessage.model_validate(m) for m in rebuild_messages(rows)]

    def delete_messages(
        self, cur: Any | None, project_id: str, conversation_key: str, message_ids: list[str]
    ) -> int:
        """Delete every row of these messages; returns how many messages it removed."""
        if not message_ids:
            return 0
        with self._cursor(cur) as cur:
            cur.execute(
                f"""DELETE FROM {self.schema}.messages
                    WHERE project_id = %s AND conversation_key = %s AND message_id = ANY(%s)
                    RETURNING message_seq""",
                (project_id, conversation_key, list(message_ids)),
            )
            return len({row[0] for row in cur.fetchall()})

    # ---------- Add jobs ----------
    def _job(self, row: tuple) -> AddJob:
        return AddJob.model_validate(dict(zip(_JOB_FIELDS, row, strict=True)))

    def get_task_jobs(self, task_id: str) -> list[AddJob]:
        # Who owns the Task is in organize_result (written by Add); the caller checks it.
        with self._tx() as cur:
            cur.execute(
                f"""SELECT {", ".join(_JOB_FIELDS)} FROM {self.schema}.add_jobs
                    WHERE task_ids @> ARRAY[%s]::text[] ORDER BY accept_time, episode_id""",
                (task_id,),
            )
            return [self._job(row) for row in cur.fetchall()]

    def claim_job(
        self,
        stage: AddStage,
        lease: timedelta,
        *,
        user_inflight_limit: int | None = None,
    ) -> AddJob | None:
        stage = AddStage(stage)
        if not AddStage.SEGMENT <= stage <= AddStage.ORGANIZE_ENTRIES:
            raise ValueError(f"Jobs are claimed in stages 1-4, not {stage}")
        if user_inflight_limit is not None and user_inflight_limit < 1:
            raise ValueError(f"user_inflight_limit must be positive, got {user_inflight_limit}")
        # The stage is a literal, not a parameter, so the plan uses the partial claim index.
        # A previous Episode that failed keeps its failed stage in failed_stage (stage 6 says
        # only that it failed), so later Episodes of its conversation wait on it at the failed
        # stage and above. An expired lease is claimed again without counting as a failure;
        # SKIP LOCKED keeps claims apart. user_inflight_limit caps how many jobs one user
        # holds at once, so a bulk import cannot occupy every thread.
        gate = ""
        if stage != AddStage.EXTRACT:
            # The previous Episode is the one episodes.previous_episode_id names.
            gate = f"""JOIN {self.schema}.episodes e ON e.id = j.episode_id
                LEFT JOIN {self.schema}.add_jobs p ON p.episode_id = e.previous_episode_id
                WHERE (p.episode_id IS NULL
                       OR (p.stage <> {int(AddStage.FAILED)} AND p.stage > {int(stage)})
                       OR (p.stage = {int(AddStage.FAILED)}
                           AND COALESCE(p.failed_stage, 0) > {int(stage)}))
                  AND"""
        busy_cte = ""
        busy_filter = ""
        if user_inflight_limit is not None:
            busy_cte = f"""busy AS (
                        SELECT user_id FROM {self.schema}.add_jobs
                        WHERE lease_until > now()
                        GROUP BY user_id HAVING count(*) >= %(inflight_limit)s
                    ),
                    """
            busy_filter = "AND j.user_id NOT IN (SELECT user_id FROM busy)"
        token = uuid.uuid4().hex  # an expired holder can never match a later claim
        label = stage.name.lower()
        params: dict[str, Any] = {"token": token, "lease": lease, "label": label}
        if user_inflight_limit is not None:
            params["inflight_limit"] = user_inflight_limit
        with self._tx() as cur:
            cur.execute(
                f"""WITH {busy_cte}claimable AS (
                        SELECT j.episode_id FROM {self.schema}.add_jobs j
                        {gate or "WHERE"} j.stage = {int(stage)}
                          AND (j.lease_until IS NULL OR j.lease_until < now())
                          AND (j.next_retry_time IS NULL OR j.next_retry_time <= now())
                          {busy_filter}
                        ORDER BY j.accept_time, j.episode_id
                        LIMIT 1 FOR UPDATE OF j SKIP LOCKED)
                    UPDATE {self.schema}.add_jobs j
                    SET lease_token = %(token)s, lease_until = now() + %(lease)s, update_time = now(),
                        stage_events = j.stage_events || jsonb_build_object(
                            'event', 'claimed', 'at', clock_timestamp(),
                            'stage', %(label)s::text, 'attempt', j.attempt,
                            'detail', jsonb_build_object('label', %(label)s::text,
                                                         'token', %(token)s::text))
                    FROM claimable WHERE j.episode_id = claimable.episode_id
                    RETURNING {", ".join(f"j.{name}" for name in _JOB_FIELDS)}""",
                params,
            )
            row = cur.fetchone()
        return self._job(row) if row else None

    def advance_job(self, cur: Any | None, job: AddJob, target_stage: AddStage) -> None:
        if AddStage(target_stage) <= job.stage:
            raise ValueError(f"A job moves forward: {job.stage} -> {target_stage}")
        values = _job_values(job)
        # Match acceptance's conversation/Space lock order. S3 and S4 write under the
        # exclusive Space gate also taken by Formation, so acquire it before the job.
        with self._cursor(cur) as cur:
            if job.stage == AddStage.SEGMENT:
                self._lock_add_conversation(cur, job.conversation_key)
            exclusive = job.stage in (AddStage.ORGANIZE_TOPICS, AddStage.ORGANIZE_ENTRIES)
            self._lock_space(cur, job.space_id, exclusive=exclusive)
            # Check the lease before any business write and lock the job before its Episode.
            cur.execute(
                f"""UPDATE {self.schema}.add_jobs
                    SET stage = %s, user_id = %s, task_ids = %s, drafts = %s,
                        organize_result = %s, topic_ids = %s, attempt = 0, error = NULL,
                        failed_stage = NULL, lease_token = NULL, lease_until = NULL,
                        next_retry_time = NULL, update_time = now()
                    WHERE episode_id = %s AND stage = %s AND lease_token = %s
                      AND lease_until > now()""",
                (int(target_stage), *values, job.episode_id, int(job.stage), job.lease_token),
            )
            if cur.rowcount == 0:
                raise LeaseLostError(f"Job {job.episode_id} is no longer held in stage {job.stage}")

    def fail_job(self, job: AddJob, error: dict[str, Any]) -> None:
        """Record a failure of the claimed stage; the third one fails the job (stage 6).

        The stage that failed goes to failed_stage: a row in stage 6 no longer says how far it
        got, and the claim gates of the later Episodes in the conversation wait on it.

        Args:
            job: The claimed job.
            error: Error details to store.
        """
        with self._tx() as cur:
            cur.execute(
                f"""UPDATE {self.schema}.add_jobs
                    SET attempt = attempt + 1,
                        stage = CASE WHEN attempt + 1 >= %s THEN {int(AddStage.FAILED)}
                                     ELSE stage END,
                        failed_stage = CASE WHEN attempt + 1 >= %s THEN stage
                                            ELSE failed_stage END,
                        error = %s, lease_token = NULL, lease_until = NULL,
                        next_retry_time = NULL, update_time = now()
                    WHERE episode_id = %s AND stage = %s AND lease_token = %s
                      AND lease_until > now()""",
                (
                    MAX_JOB_ATTEMPTS,
                    MAX_JOB_ATTEMPTS,
                    _json(error),
                    job.episode_id,
                    int(job.stage),
                    job.lease_token,
                ),
            )
            if cur.rowcount == 0:
                raise LeaseLostError(f"Job {job.episode_id} is no longer held in stage {job.stage}")

    def retry_job(
        self,
        job: AddJob,
        delay: timedelta,
        error: dict[str, Any] | None,
        *,
        count_attempt: bool = True,
    ) -> None:
        """Release the claimed job for `delay`; see BaseProjectDB.retry_job."""
        with self._tx() as cur:
            cur.execute(
                f"""UPDATE {self.schema}.add_jobs
                    SET attempt = CASE WHEN %s THEN attempt + 1 ELSE attempt END,
                        stage = CASE WHEN %s AND attempt + 1 >= %s
                                     THEN {int(AddStage.FAILED)} ELSE stage END,
                        failed_stage = CASE WHEN %s AND attempt + 1 >= %s THEN stage
                                            ELSE failed_stage END,
                        error = %s, drafts = %s, organize_result = %s,
                        lease_token = NULL, lease_until = NULL,
                        next_retry_time = now() + %s, update_time = now()
                    WHERE episode_id = %s AND stage = %s AND lease_token = %s
                      AND lease_until > now()""",
                (
                    count_attempt,
                    count_attempt,
                    MAX_JOB_ATTEMPTS,
                    count_attempt,
                    MAX_JOB_ATTEMPTS,
                    _json(error),
                    _json([draft.model_dump(mode="json") for draft in job.drafts]),
                    _json(job.organize_result.model_dump(mode="json"))
                    if job.organize_result
                    else None,
                    delay,
                    job.episode_id,
                    int(job.stage),
                    job.lease_token,
                ),
            )
            if cur.rowcount == 0:
                raise LeaseLostError(f"Job {job.episode_id} is no longer held in stage {job.stage}")

    def _close_jobs(self, cur: Any, chosen: str, params: list[Any]) -> list[str]:
        # SKIP LOCKED: an Episode that acceptance is appending to is closed on a later call.
        cur.execute(
            f"""WITH due AS ({chosen} FOR UPDATE SKIP LOCKED)
                UPDATE {self.schema}.add_jobs j
                SET stage = {int(AddStage.SEGMENT)}, close_due_time = NULL, update_time = now()
                FROM due WHERE j.episode_id = due.episode_id RETURNING j.episode_id""",
            params,
        )
        return [row[0] for row in cur.fetchall()]

    def close_due_episodes(self, limit: int = 100, *, cur: Any | None = None) -> list[str]:
        with self._cursor(cur) as cur:
            return self._close_jobs(
                cur,
                f"""SELECT episode_id FROM {self.schema}.add_jobs
                    WHERE stage = {int(AddStage.EPISODE_OPEN)} AND close_due_time <= now()
                    ORDER BY close_due_time, episode_id LIMIT %s""",
                [limit],
            )

    def close_open_episodes(
        self, space_id: str, conversation_key: str | None = None, *, cur: Any | None = None
    ) -> list[str]:
        where, params = "space_id = %s", [space_id]
        if conversation_key is not None:
            where += " AND conversation_key = %s"
            params.append(conversation_key)
        with self._cursor(cur) as cur:
            return self._close_jobs(
                cur,
                f"""SELECT episode_id FROM {self.schema}.add_jobs
                    WHERE stage = {int(AddStage.EPISODE_OPEN)} AND {where}
                    ORDER BY accept_time, episode_id""",
                params,
            )

    def split_episode(
        self,
        cur: Any | None,
        current_episode: Episode,
        new_episodes: list[Episode],
        new_jobs: list[AddJob],
    ) -> None:
        # Checks first, so bad input writes nothing: one job per new Episode, in the same order.
        if not new_episodes or [e.id for e in new_episodes] != [j.episode_id for j in new_jobs]:
            raise ValueError("new_episodes and new_jobs must name the same Episodes, in order")
        rows = [(*_job_values(j), j) for j in new_jobs]
        from psycopg2.errors import CheckViolation, ExclusionViolation
        from psycopg2.extras import execute_values

        new_ids = [e.id for e in new_episodes]
        with self._cursor(cur) as cur:
            self._lock_add_conversation(cur, current_episode.conversation_key)
            self._lock_space(cur, current_episode.space_id)
            cur.execute(
                f"SELECT 1 FROM {self.schema}.add_jobs WHERE episode_id = %s FOR UPDATE",
                (current_episode.id,),
            )
            try:
                # 1. Shrink the current Episode (same id) to the first segment. This comes
                # before the inserts: the new ranges overlap its old one, and the exclusion
                # constraint would reject them.
                cur.execute(
                    f"""UPDATE {self.schema}.episodes
                            SET message_seq_start = %s, message_seq_end = %s, first_chat_time = %s,
                                last_chat_time = %s
                            WHERE id = %s""",
                    (
                        current_episode.message_seq_start,
                        current_episode.message_seq_end,
                        current_episode.first_chat_time,
                        current_episode.last_chat_time,
                        current_episode.id,
                    ),  # fmt: skip
                )
                if cur.rowcount == 0:
                    raise ValueError(f"Episode {current_episode.id} not found")
                # 2. Insert the new Episodes; the caller chains previous_episode_id, the first
                # one pointing at the current Episode.
                execute_values(
                    cur,
                    f"""INSERT INTO {self.schema}.episodes (id, space_id, conversation_key,
                                message_seq_start, message_seq_end, previous_episode_id,
                                first_chat_time, last_chat_time) VALUES %s""",
                    [
                        (
                            e.id,
                            e.space_id,
                            e.conversation_key,
                            e.message_seq_start,
                            e.message_seq_end,
                            e.previous_episode_id,
                            e.first_chat_time,
                            e.last_chat_time,
                        )
                        for e in new_episodes
                    ],  # fmt: skip
                    page_size=len(new_episodes),
                )
                # 3. Insert their jobs at stage 2: they are already segmented, so they skip S1.
                # The current job is not touched; the worker advances it with advance_job.
                execute_values(
                    cur,
                    f"""INSERT INTO {self.schema}.add_jobs (stage, user_id, task_ids,
                                drafts, organize_result, topic_ids, episode_id, space_id,
                                conversation_key, accept_time, stage_events)
                            VALUES %s""",
                    [
                        (
                            int(AddStage.EXTRACT),
                            *values,
                            j.episode_id,
                            j.space_id,
                            j.conversation_key,
                            j.accept_time,
                            _json([event.model_dump(mode="json") for event in j.stage_events]),
                        )
                        for *values, j in rows
                    ],  # fmt: skip
                    page_size=len(rows),
                )
                # 4. Episodes that followed the current one now follow the last new Episode
                # (their jobs' claim gates read episodes.previous_episode_id). The new Episodes
                # are excluded: the first one points at the current Episode on purpose.
                cur.execute(
                    f"""UPDATE {self.schema}.episodes SET previous_episode_id = %s
                            WHERE previous_episode_id = %s AND NOT (id = ANY(%s))""",
                    (new_ids[-1], current_episode.id, new_ids),
                )
            except (ExclusionViolation, CheckViolation) as e:
                # A range overlaps another Episode, or ends before it starts. The transaction
                # is aborted; the caller's `with transaction()` rolls the whole stage back.
                raise ValueError(
                    f"Episode ranges of the split are invalid: {e.diag.message_primary}"
                ) from e

    def _lock_add_conversation(self, cur: Any, conversation_key: str) -> None:
        # Same key as Add acceptance, so split and opening a successor cannot interleave.
        key = json.dumps([self.schema, "conversation", conversation_key])
        cur.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))
