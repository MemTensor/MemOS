"""PostgreSQL + pgvector implementation of project memory storage.

Module-level API shared with the Add plugin, which installs and writes the same schema:
SCHEMA, INIT_SQL, _INIT_LOCK_KEY, render_ddl, required_extensions, install_schema and
write_change_set (runs in the caller's transaction).

PostgresProjectDB names its tables with config.schema_name.
"""

import json
import threading
import uuid

from collections.abc import Generator
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from typing import Any, Literal, NamedTuple

from memos.configs.project_db import PostgresProjectDBConfig
from memos.dependency import require_python_package
from memos.log import get_logger
from memos.project_dbs import sql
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
from memos.project_dbs.lookup import execute_lookup, lookup_stage
from memos.project_dbs.message_rows import rebuild_messages
from memos.project_dbs.pool import ProjectConnectionPool, checkout, execute_search, statement_ms
from memos.project_dbs.postgres_rows import (
    attach_entries,
    entries_from_rows,
    load_entries_by_id,
    topic_from_row,
)
from memos.project_dbs.postgres_writer import (
    refresh_topic_ranks,
    remove_topics,
    tuple_cursor,
    write_change_set,
)
from memos.project_dbs.sql import (
    _ENTRY_COLS,
    _EPISODE_FIELDS,
    _INIT_LOCK_KEY,
    _TOPIC_COLS,
    INIT_SQL,
    MIGRATIONS,
    SCHEMA,
    render_ddl,
    required_extensions,
)
from memos.project_dbs.sql import MESSAGE_FIELDS as _ROW_FIELDS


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


def install_schema(cursor: Any, ddl: str, schema: str = SCHEMA) -> str:
    """Create the schema when project_entries is missing; a current install is left untouched so
    a restart needs no DDL privileges. Run in one transaction under _INIT_LOCK_KEY. Returns
    "created" or "current"."""
    with tuple_cursor(cursor) as cur:
        cur.execute(sql.REGCLASS, (f"{schema}.project_entries",))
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
        cur.execute(sql.create_migration_table(schema))
        cur.execute(sql.migration_versions(schema))
        applied = {row[0] for row in cur.fetchall()}
        pending = [(version, body) for version, body in migrations if version not in applied]
        record = sql.mark_migration_applied(schema) if created else sql.record_migration(schema)
        for version, body in pending:
            if not created:
                cur.execute(sql.for_schema(body, schema))
            cur.execute(record, (version,))
        return [version for version, _ in pending]


# ---------- rows of the retrieval reads: Episodes, messages ----------
_HIT_FIELDS = (*_ROW_FIELDS, "episode_id", "space_id", "topic_ids")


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
        name: json_value(values[name])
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
    last_chunk = sql.last_chunk(schema)
    insert = sql.insert_message(schema)
    last: dict[tuple[str, str], int] = {}
    out: list[Message] = []
    for row in rows:
        key = (row.project_id, row.conversation_key)
        if key not in last:
            cur.execute(last_chunk, key)
            found = cur.fetchone()
            # A dictionary cursor (Add) or a tuple cursor (storage).
            last[key] = found["last"] if isinstance(found, dict) else found[0]
        last[key] += 1
        values = {**_row_values(row), "chunk_seq": last[key]}
        cur.execute(insert, tuple(values.values()))
        out.append(row.model_copy(update={"chunk_seq": last[key]}))
    return out


# A job fails for good at its third failure in one stage.
MAX_JOB_ATTEMPTS = 3


def _job_values(job: AddJob) -> tuple:
    """user_id, task_ids, drafts, organize_result, topic_ids of a job, as written."""
    return (
        job.user_id,
        list(job.task_ids),
        json_value([d.model_dump(mode="json") for d in job.drafts]),
        json_value(job.organize_result.model_dump(mode="json"))
        if job.organize_result is not None
        else None,
        list(job.topic_ids),
    )


def lock_add_key(cur: Any, schema: str, kind: str, key: str) -> None:
    """Serialize acceptance, splits and attachment writes on the same transaction key."""
    cur.execute(sql.LOCK_ADD_KEY, (json.dumps([schema, kind, key]),))


def json_value(value: Any) -> Any:
    from psycopg2.extras import Json

    return Json(value)


class EntryCandidate(NamedTuple):
    """A scoped match before fetching the entry and its decision history."""

    topic_id: str | None
    entry_id: str
    score: float
    space_id: str
    entry_type: str


class SearchSavepoints:
    """Batch consecutive top-level reads on one dedicated transaction cursor.

    A successful read can release its savepoint with the next BEGIN. Commit or
    rollback closes the last one. Call finish before reusing the cursor elsewhere.
    """

    def __init__(self, cur: Any) -> None:
        self.cur = cur
        self.previous: str | None = None

    def finish(self) -> None:
        if self.previous is not None:
            execute_search(self.cur, "release", sql.END_READ, (self.previous,))
            self.previous = None

    @contextmanager
    def read(self, timeout_ms: float) -> Generator[None, None, None]:
        from psycopg2 import DataError, OperationalError

        timeout = f"{statement_ms(timeout_ms)}ms"
        previous = self.previous
        if previous is None:
            execute_search(self.cur, "savepoint", sql.BEGIN_READ, (timeout,))
            previous, _ = self.cur.fetchone()
        else:
            execute_search(self.cur, "savepoint", sql.NEXT_READ, (previous, timeout))
        self.previous = None
        try:
            yield
        except (DataError, OperationalError) as exc:
            execute_search(self.cur, "rollback", sql.ABORT_READ)
            raise QueryAbortedError(str(exc)) from exc
        except BaseException:
            execute_search(self.cur, "rollback", sql.ABORT_READ)
            raise
        else:
            self.previous = previous


class PostgresProjectDB(BaseProjectDB):
    @require_python_package(
        import_name="psycopg2",
        install_command="pip install psycopg2-binary",
        install_link="https://pypi.org/project/psycopg2-binary/",
    )
    def __init__(self, config: PostgresProjectDBConfig):
        self.config = config
        self.schema = config.schema_name
        self._ts_config = f"{self.schema}.zh"
        logger.info(
            f"Connecting project memory PostgreSQL: {config.host}:{config.port}/{config.db_name}"
            f" (schema {self.schema})"
        )
        self.pool = ProjectConnectionPool(
            wait_timeout=config.connection_wait_timeout,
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
        self._limited_claims = threading.Lock()
        try:
            self._check_extensions()
            if config.auto_init:
                self._init_schema()
        except Exception:
            self.pool.closeall()
            raise

    # ---------- connection and init ----------
    @contextmanager
    def _tx(self) -> Generator[Any, None, None]:
        """One transaction per block: commit on success, rollback on error."""
        conn = checkout(self.pool)
        try:
            with conn, conn.cursor() as cur:
                yield cur
        finally:
            self.pool.putconn(conn)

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
        conn = checkout(self.pool)
        try:
            with conn, conn.cursor() as cur:
                lookup_stage("setup")
                timeout = statement_ms(timeout_ms)
                if timeout is not None:
                    setup = f"{sql.REPEATABLE_READ}; " if snapshot else ""
                    execute_search(cur, "setup", setup + sql.SET_TIMEOUT, (f"{timeout}ms",))
                elif snapshot:
                    cur.execute(sql.REPEATABLE_READ)
                yield cur
        finally:
            self.pool.putconn(conn)

    @contextmanager
    def savepoint(self, cur: Any, timeout_ms: float) -> Generator[None, None, None]:
        with tuple_cursor(cur) as cur:
            block = SearchSavepoints(cur)
            with block.read(timeout_ms):
                yield
            block.finish()

    def _check_extensions(self) -> None:
        required = required_extensions(self.config.text_search_parser)
        with self._tx() as cur:
            cur.execute(sql.INSTALLED_EXTENSIONS, (required,))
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
            cur.execute(sql.LOCK_INIT, (_INIT_LOCK_KEY,))
            outcome = install_schema(cur, ddl, self.schema)
            migrated = migrate_schema(cur, schema=self.schema, created=outcome == "created")
        if outcome != "current":
            logger.info("Project memory schema %s %s", self.schema, outcome)
        if migrated:
            logger.info("Project memory schema %s migrated %s", self.schema, migrated)

    def close(self) -> None:
        self.pool.closeall()

    # ---------- spaces ----------
    @staticmethod
    def _space(row: tuple) -> Space:
        return Space.model_validate(dict(zip(sql.SPACE_FIELDS, row, strict=False)))

    def create_space(
        self,
        project_id: str,
        space_name: str,
        instructions: str | None = None,
    ) -> Space:
        space_id = str(uuid.uuid4())
        with self._tx() as cur:
            cur.execute(
                sql.create_space(self.schema),
                (space_id, project_id, space_name, instructions or None),
            )
            return self._space(cur.fetchone())

    def assert_spaces(self, space_ids: list[str]) -> list[Space]:
        ordered = list(dict.fromkeys(space_ids))
        if not ordered:
            return []
        with self._tx() as cur:
            cur.execute(sql.spaces_by_id(self.schema), (ordered,))
            found = {row[0]: self._space(row) for row in cur.fetchall()}
        missing = [space for space in ordered if space not in found]
        if missing:
            raise SpaceNotFoundError(f"Space not found: {missing}")
        return [found[space_id] for space_id in ordered]

    def search_spaces(self, space_ids: list[str]) -> tuple[set[str], bool]:
        """Validate every space and check content in one statement snapshot."""
        with self.transaction(snapshot=False) as cur:
            execute_search(cur, "validate", sql.search_spaces(self.schema), (space_ids,))
            rows = cur.fetchall()
        if not space_ids or {row[0] for row in rows} != set(space_ids):
            raise SpaceNotFoundError("Space not found")
        return {row[1] for row in rows}, not any(row[2] for row in rows)

    def update_space(
        self, space_id: str, space_name: str | None = None, instructions: str | None = None
    ) -> None:
        with self._tx() as cur:
            cur.execute(*sql.update_space(self.schema, space_id, space_name, instructions))

    def delete_space(self, space_id: str) -> None:
        # Topics, entries and Episodes go with it through ON DELETE CASCADE.
        with self._tx() as cur:
            if not self._lock_space(cur, space_id, exclusive=True):
                return
            self._lock_space_jobs(cur, space_id)
            cur.execute(sql.delete_space(self.schema), (space_id,))

    def get_space(self, space_id: str) -> Space | None:
        with self._tx() as cur:
            cur.execute(sql.get_space(self.schema), (space_id,))
            row = cur.fetchone()
        return self._space(row) if row else None

    # ---------- topic and entry reads ----------
    @staticmethod
    def _page(
        cur: Any, queries: tuple[str, str, list[Any]], page: int, size: int | None
    ) -> tuple[int, list[tuple]]:
        count, rows, params = queries
        cur.execute(count, params)
        total = cur.fetchone()[0]
        # LIMIT NULL is no limit.
        cur.execute(rows, [*params, size, (page - 1) * size if size is not None else 0])
        return total, cur.fetchall()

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
        queries = sql.topic_page(self.schema, space_id, filters, published_only=published_only)
        with self._tx() as cur:
            total, rows = self._page(cur, queries, page, size)
            topics = {row[0]: topic_from_row(row) for row in rows}
            if topics and preview_size > 0:
                # The latest modified entries per type, newest first (timeline too).
                cur.execute(
                    # An entry may belong to several Topics: fan it out once per Topic so the
                    # newest N are picked per Topic, then append it to each Topic of the page.
                    sql.preview_entries(self.schema),
                    (space_id, list(topics), int(EntryStatus.ACTIVE), preview_size),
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
        queries = sql.entry_page(self.schema, topic_id, entry_type, filters)
        with self._tx() as cur:
            total, rows = self._page(cur, queries, page, size)
            items = entries_from_rows(cur, rows, with_children=True, schema=self.schema)
        return Page[AnyEntry](items=items, total=total, page=page, size=size)

    def _topics_by_id(self, cur: Any, topic_ids: list[str], with_entries: bool) -> dict:
        execute_lookup(cur, sql.topics_by_id(self.schema), (list(topic_ids),), "topic_details")
        topics = {row[0]: topic_from_row(row) for row in cur.fetchall()}
        if topics and with_entries:
            execute_lookup(
                cur, sql.topic_entries(self.schema), (list(topics), int(EntryStatus.ACTIVE))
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

    def get_entry(self, entry_id: str, *, cur: Any | None = None) -> AnyEntry | None:
        with self._cursor(cur) as cur:
            # Live conflicts have their own details. Historical ones resolve via the owner.
            execute_lookup(cur, sql.get_entry(self.schema), (entry_id, int(EntryStatus.ACTIVE)))
            rows = cur.fetchall()
            if not rows and entry_id.startswith("decision_"):
                # Formation can fold a previously public, unfiled Decision into another
                # conclusion. Direct IDs and child rows always take precedence.
                execute_lookup(
                    cur,
                    sql.get_merged_decision(self.schema),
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
            # Rank refresh writes all member Topics. Take them before the Decision,
            # in the same order as publication, even for a shared Decision.
            target = (decision_id, int(EntryStatus.ACTIVE), expected_update_time)
            cur.execute(sql.decision_topic_ids(self.schema), target)
            scope = cur.fetchone()
            if scope is None:
                raise UpdateConflictError(
                    f"Decision {decision_id} changed since {expected_update_time.isoformat()}"
                )
            cur.execute(sql.lock_rank_topics(self.schema), scope)
            locked = {row[0] for row in cur.fetchall()}
            cur.execute(
                sql.update_decision(self.schema),
                (content, embedding, *target, int(EntryStatus.CONFLICT)),
            )
            row = cur.fetchone()
            # A move can add a Topic while we wait without changing the content
            # timestamp. Roll back rather than take more Topic locks after the Entry.
            if row is None or not locked.issuperset(row[0] or []):
                raise UpdateConflictError(
                    f"Decision {decision_id} changed since {expected_update_time.isoformat()}"
                )
            refresh_topic_ranks(cur, list(row[0] or []), self.schema)  # its open conflicts are gone

    def delete_topics(self, topic_ids: list[str]) -> None:
        remove_topics(self._tx, topic_ids, self.schema)

    def clear_space(self, space_id: str) -> None:
        with self._tx() as cur:
            # FOR UPDATE waits for write_change_set and Add acceptance, both of which hold
            # FOR KEY SHARE on this space.
            if not self._lock_space(cur, space_id, exclusive=True):
                raise SpaceNotFoundError(f"Space not found: {space_id}")
            self._lock_space_jobs(cur, space_id)
            # clock_timestamp(), not now(): stamp the moment the clear takes effect, after
            # waiting for in-flight write-backs, so tasks accepted before it are rejected.
            # A new Formation round starts from scratch.
            cur.execute(sql.clear_space(self.schema), (space_id,))
            # A whole Space clear includes unfiled entries, which have no Topic to forget.
            cur.execute(sql.delete_space_entries(self.schema), (space_id,))
            cur.execute(sql.delete_space_topics(self.schema), (space_id,))
            # add_jobs, including its events, cascades with the Episodes; messages and Turns
            # belong to the project and may be shared with other spaces, so they stay.
            cur.execute(sql.delete_space_episodes(self.schema), (space_id,))

    def _lock_space(self, cur: Any, space_id: str, *, exclusive: bool = False) -> bool:
        """Acquire the Space gate used before job and Episode rows."""
        cur.execute(sql.lock_space(self.schema, exclusive=exclusive), (space_id,))
        return cur.fetchone() is not None

    def _lock_space_jobs(self, cur: Any, space_id: str) -> None:
        cur.execute(sql.lock_space_jobs(self.schema), (space_id,))

    # ---------- search ----------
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
        statement, params = sql.search_topics(
            self.schema, space_ids, query, filters, top_k, conversation_id
        )
        with self._cursor(cur) as cur:
            execute_search(cur, "topic_vector" if semantic else "topic_fulltext", statement, params)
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
        min_score: float | None = None,
        _candidates_only: bool = False,
        *,
        per_unfiled_space: int | None = None,
    ) -> list[EntryHit] | list[EntryCandidate]:
        """The entry stage of retrieval: ACTIVE entries and decision child rows in the scope
        (and topic_ids when given), a child folded into its decision, the best measure per
        (topic, entry), at most per_topic entries per topic; ties put the topics of
        conversation_id first; at most top_k (None: all). Scores are ts_rank_cd, or
        1 - cosine distance."""
        semantic = not isinstance(query, str)
        statement, params = sql.search_entries(
            self.schema,
            space_ids,
            query,
            filters,
            top_k,
            per_topic,
            topic_ids,
            entry_types,
            conversation_id,
            candidates_only=_candidates_only,
            per_unfiled_space=per_unfiled_space,
        )
        with self._cursor(cur) as cur:
            execute_search(cur, "entry_vector" if semantic else "entry_fulltext", statement, params)
            rows = cur.fetchall()
            # Filter after the per-topic and global limits. The winning score may
            # come from a child, not the Decision whose details we are loading.
            if semantic and min_score is not None:
                rows = [row for row in rows if 1 - row[2] >= min_score]
            if _candidates_only:
                return [
                    EntryCandidate(
                        None if topic_id.startswith("unfiled:") else topic_id,
                        entry_id,
                        1 - measure if semantic else measure,
                        space_id,
                        entry_type,
                    )
                    for topic_id, entry_id, measure, space_id, entry_type in rows
                ]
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
        per_unfiled_space: int | None = None,
        topic_ids: list[str] | None = None,
        entry_types: list[str] | None = None,
        conversation_id: str | None = None,
        min_score: float | None = None,
        _candidates_only: bool = False,
    ) -> list[EntryHit] | list[EntryCandidate]:
        if self._no_entries(space_ids, top_k, per_topic, topic_ids, entry_types):
            return []
        return self._search_entries(
            cur, query_vec, space_ids, filters, top_k, per_topic, topic_ids,
            entry_types, conversation_id, min_score, _candidates_only,
            per_unfiled_space=per_unfiled_space,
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
        per_unfiled_space: int | None = None,
        topic_ids: list[str] | None = None,
        entry_types: list[str] | None = None,
        conversation_id: str | None = None,
        _candidates_only: bool = False,
    ) -> list[EntryHit] | list[EntryCandidate]:
        text = query_text.strip()
        if not text or self._no_entries(space_ids, top_k, per_topic, topic_ids, entry_types):
            return []
        return self._search_entries(
            cur, text, space_ids, filters, top_k, per_topic, topic_ids, entry_types,
            conversation_id, _candidates_only=_candidates_only, per_unfiled_space=per_unfiled_space,
        )  # fmt: skip

    # ---------- retrieval reads: Episodes, messages, Turns ----------
    def _search_episodes(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query: str | list[float],
        top_k: int,
        filters: list[TopicFilter] | None,
    ) -> list[EpisodeHit]:
        semantic = not isinstance(query, str)
        statement, params = sql.search_episodes(self.schema, space_ids, query, top_k, filters)
        with self._cursor(cur) as cur:
            execute_search(
                cur, "episode_vector" if semantic else "episode_fulltext", statement, params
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

    def _message_hits(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query: str | list[float],
        top_k: int,
        filters: list[TopicFilter] | None,
        *,
        turns: bool = False,
    ) -> list[MessageRowHit]:
        if top_k <= 0 or (space_ids is not None and not space_ids):
            return []
        statement, params = sql.message_hits(
            self.schema, space_ids, query, top_k, filters, turns=turns
        )
        with self._cursor(cur) as cur:
            operation = "message_fulltext" if isinstance(query, str) else "message_vector"
            execute_search(cur, "turn_vector" if turns else operation, statement, params)
            rows = cur.fetchall()
        return [_hit(row) for row in rows]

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
        if not query_text.strip():
            return []
        return self._message_hits(cur, space_ids, query_text, top_k, filters)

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
        return self._message_hits(cur, space_ids, query_vec, top_k, filters)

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
        return self._message_hits(cur, space_ids, query_vec, top_k, filters, turns=True)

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
        covering, params = sql.covering_episode(self.schema, space_ids)
        with self._cursor(cur) as cur:
            cur.execute(
                sql.search_messages(self.schema, covering),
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
        visible, params = sql.visible_episodes(space_ids)
        with self._cursor(cur) as cur:
            cur.execute(
                sql.messages_by_ids(self.schema, visible),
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
        visible, params = sql.visible_episodes(space_ids, conversation_key, message=True)
        with self._tx() as cur:
            cur.execute(sql.find_message(self.schema, visible), [memory_id, *params])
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
        visible, params = sql.visible_episodes(space_ids)
        with self._tx() as cur:
            # One statement: the number of projects the visible messages belong to, and the
            # rows of the page of messages; a single row of NULLs when the page is empty.
            cur.execute(
                sql.conversation_messages(self.schema, visible), [conversation_key, *params, limit]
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
        *,
        cur: Any | None = None,
    ) -> list[Episode]:
        visible, params = sql.visible_episodes(space_ids, conversation_key)
        with self._cursor(cur) as cur:
            execute_lookup(cur, sql.find_episode(self.schema, visible), [memory_id, *params])
            return [_episode(row) for row in cur.fetchall()]

    # ---------- Add: Episodes, messages, Turns ----------
    def get_episodes(self, episode_ids: list[str]) -> list[Episode]:
        if not episode_ids:
            return []
        with self._tx() as cur:
            cur.execute(sql.get_episodes(self.schema), (list(episode_ids),))
            found = {row[0]: _episode(row) for row in cur.fetchall()}
        return [found[i] for i in dict.fromkeys(episode_ids) if i in found]

    def list_episode_messages(self, episode_id: str) -> list[SourceMessage]:
        """The Episode's messages, rebuilt whole from the rows of their fields."""
        with self._tx() as cur:
            cur.execute(sql.episode_messages(self.schema), (episode_id,))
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
                sql.update_episode(self.schema),
                (
                    summary,
                    sql.vector_text(embedding) if embedding is not None else None,
                    episode_id,
                ),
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
            cur.execute(sql.pending_message_vectors(self.schema), (max_attempts, limit))
            return [_row(row) for row in cur.fetchall()]

    def set_message_vectors(self, cur: Any | None, results: dict[str, list[float] | None]) -> None:
        """Record one row-vector attempt per row id: a vector marks it done, None failed."""
        if not results:
            return
        with self._cursor(cur) as cur:
            for row_id, vector in results.items():
                cur.execute(
                    sql.set_message_vector(self.schema),
                    (
                        sql.vector_text(vector) if vector is not None else None,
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
            cur.execute(sql.pending_turns(self.schema), (max_attempts, limit))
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
                    sql.set_turn_vector(self.schema),
                    (
                        sql.vector_text(vector) if vector is not None else None,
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
            cur.execute(sql.turn_messages(self.schema), (project_id, conversation_key, turn_seq))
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
                sql.delete_messages(self.schema), (project_id, conversation_key, list(message_ids))
            )
            return len({row[0] for row in cur.fetchall()})

    # ---------- Add jobs ----------
    def _job(self, row: tuple) -> AddJob:
        return AddJob.model_validate(dict(zip(sql.JOB_FIELDS, row, strict=True)))

    def get_task_jobs(self, task_id: str) -> list[AddJob]:
        # Who owns the Task is in organize_result (written by Add); the caller checks it.
        with self._tx() as cur:
            cur.execute(sql.task_jobs(self.schema), (task_id,))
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
        token = uuid.uuid4().hex  # an expired holder can never match a later claim
        label = stage.name.lower()
        params: dict[str, Any] = {"token": token, "lease": lease, "label": label}
        if user_inflight_limit is not None:
            params["inflight_limit"] = user_inflight_limit
        # Parallel checkouts can observe the same pre-claim count. Only capped
        # claims need serialization, before they borrow a database connection.
        guard = self._limited_claims if user_inflight_limit is not None else nullcontext()
        with guard, self._tx() as cur:
            cur.execute(
                sql.claim_job(self.schema, stage, limit_inflight=user_inflight_limit is not None),
                params,
            )
            row = cur.fetchone()
            if not row:
                return None
            job = self._job(row)
            if (
                stage in (AddStage.EXTRACT, AddStage.ORGANIZE_ENTRIES)
                and job.organize_result
                and getattr(job.organize_result, f"s{int(stage)}_expirations", 0)
                >= MAX_JOB_ATTEMPTS
            ):
                # Same row lock and transaction as the claim. No new worker is dispatched.
                cur.execute(sql.expire_job(self.schema, stage), (job.episode_id, token))
                return None
            return job

    def _update_held_job(self, cur: Any, job: AddJob, statement: str, params: tuple) -> None:
        """All state changes require an unexpired lease on this exact job and stage."""
        # A row lock alone does not change its tuple version. PostgreSQL may have
        # evaluated the UPDATE predicate before waiting, while the lease was live.
        cur.execute(sql.lock_add_job(self.schema), (job.episode_id,))
        cur.execute(statement, (*params, job.episode_id, int(job.stage), job.lease_token))
        if cur.rowcount == 0:
            raise LeaseLostError(f"Job {job.episode_id} is no longer held in stage {job.stage}")

    def renew_extract_job(self, job: AddJob, lease: timedelta) -> None:
        """Renew only the live S2 owner, after locking and rechecking the database clock."""
        if job.stage != AddStage.EXTRACT or lease <= timedelta(0):
            raise ValueError("An extraction renewal requires S2 and a positive lease")
        with self._tx() as cur:
            self._update_held_job(cur, job, sql.renew_job(self.schema), (lease,))

    def renew_entry_job(self, job: AddJob, lease: timedelta) -> None:
        """A stale token can neither resurrect an expired lease nor extend its successor."""
        if job.stage != AddStage.ORGANIZE_ENTRIES or lease <= timedelta(0):
            raise ValueError("An entry renewal requires S4 and a positive lease")
        with self._tx() as cur:
            self._update_held_job(cur, job, sql.renew_job(self.schema), (lease,))

    def advance_job(self, cur: Any | None, job: AddJob, target_stage: AddStage) -> None:
        if AddStage(target_stage) <= job.stage:
            raise ValueError(f"A job moves forward: {job.stage} -> {target_stage}")
        values = _job_values(job)
        # Space lifecycle before Job, matching clear/delete. S3 serializes queue
        # registration only on the Topics selected by the current Episode.
        with self._cursor(cur) as cur:
            if job.stage == AddStage.SEGMENT:
                self._lock_add_conversation(cur, job.conversation_key)
            self._lock_space(cur, job.space_id)
            # Check the lease before any business write and lock the job before its Episode.
            self._update_held_job(
                cur,
                job,
                sql.advance_job(self.schema, job.stage),
                (int(target_stage), *values),
            )

    def fail_job(
        self, job: AddJob, error: dict[str, Any], *, entry_run: dict | None = None
    ) -> None:
        """Record a failure of the claimed stage; the third one fails the job (stage 6).

        The stage that failed goes to failed_stage: a row in stage 6 no longer says how far it
        got, and the claim gates of the later Episodes in the conversation wait on it.

        Args:
            job: The claimed job.
            error: Error details to store.
            entry_run: Stage cost and diagnostics to record with the transition.
        """
        with self._tx() as cur:
            self._update_held_job(
                cur,
                job,
                sql.fail_job(self.schema),
                (
                    MAX_JOB_ATTEMPTS,
                    MAX_JOB_ATTEMPTS,
                    json_value(error),
                ),
            )
            self._record_release(cur, job, error, entry_run, count_attempt=True)

    def retry_job(
        self,
        job: AddJob,
        delay: timedelta,
        error: dict[str, Any] | None,
        *,
        count_attempt: bool = True,
        entry_run: dict | None = None,
    ) -> None:
        """Release the claimed job for `delay`; see BaseProjectDB.retry_job."""
        budget = MAX_JOB_ATTEMPTS
        if job.stage == AddStage.ORGANIZE_ENTRIES and entry_run and "s4_attempt_limit" in entry_run:
            entry_run = dict(entry_run)
            budget = entry_run.pop("s4_attempt_limit")
        with self._tx() as cur:
            if not count_attempt and entry_run and entry_run.get("reason") == "POOL_BUSY":
                self._update_held_job(cur, job, sql.release_for_pool(self.schema), (delay,))
                self._record_release(cur, job, None, entry_run, count_attempt=False)
                return
            self._update_held_job(
                cur,
                job,
                sql.retry_job(self.schema),
                (
                    count_attempt,
                    count_attempt,
                    budget,
                    count_attempt,
                    budget,
                    json_value(error) if error is not None else None,
                    json_value([draft.model_dump(mode="json") for draft in job.drafts]),
                    json_value(job.organize_result.model_dump(mode="json"))
                    if job.organize_result
                    else None,
                    delay,
                ),
            )
            self._record_release(cur, job, error, entry_run, count_attempt=count_attempt)

    def _record_release(
        self, cur: Any, job: AddJob, error: dict | None, run: dict | None, *, count_attempt: bool
    ) -> None:
        """Use the guarded UPDATE result, including S4's remaining retry budget."""
        stage, retry_at = cur.fetchone()
        final = stage == AddStage.FAILED
        label = job.stage.name.lower()
        detail = {
            **(run or {}),
            "label": label,
            "token": job.lease_token,
            "applied": True,
            "reason": (error or {}).get("reason") or (run or {}).get("reason"),
            "outcome": "failed" if final else None,
            "next_stage": "failed" if final else "retry_wait" if count_attempt else "deferred",
            "retry_at": retry_at.isoformat() if retry_at and not final else None,
        }
        if not count_attempt:
            detail.pop("error", None)
            if detail["reason"] == "POOL_BUSY":
                detail["next_stage"] = "pool_wait"
        cur.execute(
            sql.job_event(self.schema),
            ("stage_done", label, job.attempt, json_value(detail), job.episode_id),
        )
        if final:
            outcome = {"outcome": "failed", "reason": detail["reason"]}
            cur.execute(
                sql.job_event(self.schema),
                ("finished", "failed", job.attempt, json_value(outcome), job.episode_id),
            )

    def _close_jobs(self, cur: Any, chosen: str, params: list[Any]) -> list[str]:
        # SKIP LOCKED: an Episode that acceptance is appending to is closed on a later call.
        cur.execute(sql.close_jobs(self.schema, chosen), params)
        return [row[0] for row in cur.fetchall()]

    def close_due_episodes(self, limit: int = 100, *, cur: Any | None = None) -> list[str]:
        with self._cursor(cur) as cur:
            return self._close_jobs(cur, sql.due_jobs(self.schema), [limit])

    def close_open_episodes(
        self, space_id: str, conversation_key: str | None = None, *, cur: Any | None = None
    ) -> list[str]:
        with self._cursor(cur) as cur:
            return self._close_jobs(cur, *sql.open_jobs(self.schema, space_id, conversation_key))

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
            cur.execute(sql.lock_add_job(self.schema), (current_episode.id,))
            try:
                # 1. Shrink the current Episode (same id) to the first segment. This comes
                # before the inserts: the new ranges overlap its old one, and the exclusion
                # constraint would reject them.
                cur.execute(
                    sql.shrink_episode(self.schema),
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
                    sql.insert_episodes(self.schema),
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
                    sql.insert_split_jobs(self.schema),
                    [
                        (
                            int(AddStage.EXTRACT),
                            *values,
                            j.episode_id,
                            j.space_id,
                            j.conversation_key,
                            j.accept_time,
                            json_value([event.model_dump(mode="json") for event in j.stage_events]),
                            e.previous_episode_id,
                        )
                        for (*values, j), e in zip(rows, new_episodes, strict=True)
                    ],  # fmt: skip
                    page_size=len(rows),
                )
                # 4. Relink only existing successors. Do not wait on their job rows:
                # each successor refreshes its own gate when it advances out of S1.
                cur.execute(
                    sql.relink_episodes(self.schema), (new_ids[-1], current_episode.id, new_ids)
                )
            except (ExclusionViolation, CheckViolation) as e:
                # A range overlaps another Episode, or ends before it starts. The transaction
                # is aborted; the caller's `with transaction()` rolls the whole stage back.
                raise ValueError(
                    f"Episode ranges of the split are invalid: {e.diag.message_primary}"
                ) from e

    def _lock_add_conversation(self, cur: Any, conversation_key: str) -> None:
        # Same key as Add acceptance, so split and opening a successor cannot interleave.
        lock_add_key(cur, self.schema, "conversation", conversation_key)
