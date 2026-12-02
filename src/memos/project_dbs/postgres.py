"""PostgreSQL + pgvector implementation of project memory storage.

Module-level API shared with the Add plugin, which installs and writes the same schema:
SCHEMA, INIT_SQL, _INIT_LOCK_KEY, render_ddl, required_extensions, install_schema and
write_change_set (runs in the caller's transaction).

PostgresProjectDB names its tables with config.schema_name.
"""

import json
import re
import uuid

from collections.abc import Generator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from memos.configs.project_db import PostgresProjectDBConfig
from memos.dependency import require_python_package
from memos.log import get_logger
from memos.project_dbs.base import MAX_DOMAINS_PER_SPACE, BaseProjectDB
from memos.project_dbs.exceptions import (
    AmbiguousConversationError,
    DomainAlreadyExistsError,
    DomainInUseError,
    DomainLimitExceededError,
    DomainNotFoundError,
    DomainRenameConflictError,
    ProjectDBError,
    QueryAbortedError,
    SpaceNotFoundError,
    UpdateConflictError,
)
from memos.project_dbs.item import (
    AnyEntry,
    ConversationMessage,
    Domain,
    DomainUpdate,
    EntryHit,
    EntryStatus,
    Episode,
    EpisodeHit,
    EvidenceMessage,
    EvidenceTurn,
    MessageHit,
    Page,
    SearchHit,
    Space,
    Topic,
    TopicChangeResult,
    TopicChangeSet,
    TopicFilter,
    Turn,
    TurnHit,
)
from memos.project_dbs.postgres_migration import (
    is_legacy_layout,
    migrate_legacy_layout,
    upgrade_spec_layout,
)
from memos.project_dbs.postgres_rows import (
    _ENTRY_COLS,
    _TOPIC_COLS,
    ENTRY_TIME_COLUMNS,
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
from memos.project_dbs.postgres_writer import refresh_topic_ranks, tuple_cursor, write_change_set


__all__ = [
    "INIT_SQL",
    "SCHEMA",
    "_ENTRY_COLS",
    "_INIT_LOCK_KEY",
    "_TOPIC_COLS",
    "PostgresProjectDB",
    "install_schema",
    "is_legacy_layout",
    "migrate_legacy_layout",
    "rename_conflict",
    "render_ddl",
    "required_extensions",
    "write_change_set",
]

logger = get_logger(__name__)

INIT_SQL = Path(__file__).with_name("sql") / "postgres_init.sql"
# pg_advisory_lock key: only one instance runs the DDL when several start together.
_INIT_LOCK_KEY = 0x50524F4A  # "PROJ"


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
    """Create the schema when project_entries is missing and migrate a legacy layout in
    place (see postgres_migration); a current install is left untouched so a restart needs
    no DDL privileges. Run in one transaction under _INIT_LOCK_KEY.
    An install of an earlier spec revision is upgraded in place (upgrade_spec_layout) and an
    install missing a later index gets it. Returns "created", "migrated", "upgraded",
    "updated" (indexes only) or "current"."""
    with tuple_cursor(cursor) as cur:
        cur.execute("SELECT to_regclass(%s)", (f"{schema}.project_entries",))
        if cur.fetchone()[0] is None:
            cur.execute(ddl)
            return "created"
        if is_legacy_layout(cur, schema):
            migrate_legacy_layout(cur, ddl, schema)
            return "migrated"
        upgraded = upgrade_spec_layout(cur, ddl, schema)
        # Indexes added after the first install; the DDL is IF NOT EXISTS throughout.
        missing = []
        for added in (
            "idx_episodes_previous",
            "idx_topics_space_last_chat",
            "idx_entries_topic_chat",
        ):
            cur.execute("SELECT to_regclass(%s)", (f"{schema}.{added}",))
            if cur.fetchone()[0] is None:
                missing.append(added)
        if missing:
            cur.execute(ddl)
        if upgraded or missing:
            # Superseded by the conversation-time indexes above.
            cur.execute(
                f"DROP INDEX IF EXISTS {schema}.idx_topics_space_updated, "
                f"{schema}.idx_entries_topic"
            )
            return "upgraded" if upgraded else "updated"
    return "current"


def rename_conflict(names: dict[str, str], updates: list[DomainUpdate]) -> ProjectDBError:
    """The error for an update_domains batch that hit the unique name of the space, from the
    space's current domains (domain_id -> name, read after the failed write rolled back): the
    first item in request order whose new name is the current name of another domain or the
    new name of an earlier item. DomainAlreadyExistsError if no item matches (the domains
    changed in between)."""
    taken: set[str] = set()
    for item in updates:
        old, new = names.get(item.domain_id), item.new_domain
        if old is None or new is None:
            continue
        if new in taken or any(n == new and i != item.domain_id for i, n in names.items()):
            return DomainRenameConflictError(f"Domain rename conflict: {old} -> {new}", old, new)
        taken.add(new)
    return DomainAlreadyExistsError("Domain rename conflicts with an existing name")


# ---------- rows of the retrieval reads: Episodes, messages, Turns ----------
_EPISODE_FIELDS = ("id", "space_id", "conversation_key", "message_seq_start", "message_seq_end",
                   "previous_episode_id", "topic_id", "episode_summary", "first_chat_time",
                   "last_chat_time", "create_time")  # fmt: skip
_MESSAGE_FIELDS = ("message_id", "conversation_key", "space_id", "episode_id", "topic_id",
                   "content", "role", "role_id", "role_name", "agent_id", "tool_calls",
                   "tool_call_id", "chat_time", "task_id")  # fmt: skip
_CONVERSATION_FIELDS = ("message_id", "role", "content", "chat_time", "role_id", "role_name",
                        "tool_calls", "tool_call_id", "message_seq")  # fmt: skip
_EPISODE_COLS = ", ".join(f"e.{name}" for name in _EPISODE_FIELDS)
# The Episode columns come from the Episode the message or Turn is read through.
_MESSAGE_COLS = (
    "m.message_id, m.conversation_key, e.space_id, e.id, e.topic_id, m.content, m.role, "
    "m.role_id, m.role_name, m.agent_id, m.tool_calls, m.tool_call_id, m.chat_time, m.task_id"
)
_TURN_COLS = (
    "u.turn_id, u.conversation_key, u.project_id, u.message_ids, u.content, e.space_id, e.id, "
    "e.topic_id"
)
# Any query term matches: plainto_tsquery ANDs the terms, so turn & into |.
# Parameters: the text search configuration, the query text.
_ANY_TERMS = "replace(plainto_tsquery(%s::regconfig, %s)::text, ' & ', ' | ')::tsquery"


def _vector_text(query_vec: list[float]) -> str:
    """A query vector as JSON text, the way retrieval sends it."""
    return json.dumps([float(x) for x in query_vec], allow_nan=False)


def _episode(row: tuple) -> Episode:
    return Episode.model_validate(dict(zip(_EPISODE_FIELDS, row, strict=True)))


def _message(row: tuple) -> dict:
    return dict(zip(_MESSAGE_FIELDS, row, strict=True))


def _turn(row: tuple) -> dict:
    turn_id, conversation_key, project_id, ids, content, space_id, episode_id, topic_id = row
    return {
        "turn": Turn(project_id=project_id, conversation_key=conversation_key, turn_id=turn_id,
                     message_ids=list(ids), content=content),
        "space_id": space_id,
        "episode_id": episode_id,
        "topic_id": topic_id,
    }  # fmt: skip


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
        conn = self.pool.getconn()
        try:
            with conn, conn.cursor() as cur:
                yield cur
        finally:
            # The pool discards connections that were lost, e.g. after a DB restart.
            self.pool.putconn(conn)

    @contextmanager
    def _cursor(self, cur: Any) -> Generator[Any, None, None]:
        """The caller's transaction `cur` when given, else a transaction of its own."""
        if cur is None:
            with self._tx() as cur:
                yield cur
        else:
            with tuple_cursor(cur) as cur:
                yield cur

    @contextmanager
    def transaction(self, timeout_ms: float | None = None) -> Generator[Any, None, None]:
        conn = self.pool.getconn()
        try:
            with conn, conn.cursor() as cur:
                # One snapshot for every statement of the block.
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                if timeout_ms is not None:
                    cur.execute("SET LOCAL statement_timeout = %s", (f"{round(timeout_ms)}ms",))
                yield cur
        finally:
            self.pool.putconn(conn)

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
        if outcome != "current":
            logger.info("Project memory schema %s %s", self.schema, outcome)

    def close(self) -> None:
        self.pool.closeall()

    # ---------- spaces ----------
    _SPACE_COLS = "id, project_id, space_name, instructions, create_time, update_time, clear_time"
    _DOMAIN_COLS = "id, space_id, domain, description"

    @staticmethod
    def _space(row: tuple) -> Space:
        names = ("id", "project_id", "space_name", "instructions", "create_time", "update_time",
                 "clear_time")  # fmt: skip
        return Space.model_validate(dict(zip(names, row, strict=True)))

    @staticmethod
    def _domain(row: tuple) -> Domain:
        return Domain(id=row[0], space_id=row[1], domain=row[2], description=row[3])

    def _lock_space(self, cur: Any, space_id: str) -> None:
        """Lock the space row for a domain batch so concurrent batches run one at a time and
        the cap cannot be overshot. FOR NO KEY UPDATE lets topic inserts (FOR KEY SHARE
        through the foreign key) go on. A missing space locks nothing."""
        cur.execute(
            f"SELECT 1 FROM {self.schema}.spaces WHERE id = %s FOR NO KEY UPDATE", (space_id,)
        )

    def _insert_domains(self, cur: Any, space_id: str, domains: list[Domain]) -> list[Domain]:
        """Insert in one statement and return the newly registered rows, in insert order;
        existing names are skipped. A missing space is SpaceNotFoundError (foreign key)."""
        from psycopg2 import errors
        from psycopg2.extras import execute_values

        try:
            rows = execute_values(
                cur,
                f"""INSERT INTO {self.schema}.domains (id, space_id, domain, description)
                    VALUES %s ON CONFLICT (space_id, domain) DO NOTHING
                    RETURNING {self._DOMAIN_COLS}""",
                [(str(uuid.uuid4()), space_id, item.domain, item.description) for item in domains],
                fetch=True,
            )
        except errors.ForeignKeyViolation as e:
            raise SpaceNotFoundError(f"Space not found: {space_id}") from e
        return [self._domain(row) for row in rows]

    @staticmethod
    def _limit_exceeded(space_id: str) -> DomainLimitExceededError:
        return DomainLimitExceededError(
            f"Space {space_id} would exceed {MAX_DOMAINS_PER_SPACE} domains"
        )

    def create_space(
        self,
        project_id: str,
        space_name: str,
        instructions: str | None = None,
        domains: list[Domain] | None = None,
    ) -> tuple[Space, list[Domain]]:
        space_id = str(uuid.uuid4())
        with self._tx() as cur:
            cur.execute(
                f"""INSERT INTO {self.schema}.spaces (id, project_id, space_name, instructions)
                    VALUES (%s, %s, %s, %s) RETURNING {self._SPACE_COLS}""",
                (space_id, project_id, space_name, instructions or None),
            )
            space = self._space(cur.fetchone())
            # The space is not visible to others yet, so the inserted rows are all its domains.
            created = self._insert_domains(cur, space_id, domains) if domains else []
            if len(created) > MAX_DOMAINS_PER_SPACE:
                raise self._limit_exceeded(space_id)  # rolls the space back too
        return space, created

    def assert_spaces(self, space_ids: list[str], domains: list[str] | None = None) -> list[Space]:
        ordered = list(dict.fromkeys(space_ids))
        if not ordered:
            return []
        cols = ", ".join(f"s.{name}" for name in self._SPACE_COLS.split(", "))
        with self._tx() as cur:
            # Each space once with no domain, plus one row per registered domain asked for.
            cur.execute(
                f"""SELECT {cols}, d.domain FROM {self.schema}.spaces s
                    LEFT JOIN {self.schema}.domains d
                        ON d.space_id = s.id AND d.domain = ANY(%s)
                    WHERE s.id = ANY(%s)""",
                (list(domains or []), ordered),
            )
            rows = cur.fetchall()
        found = {row[0]: self._space(row[:-1]) for row in rows}
        registered = {(row[0], row[-1]) for row in rows if row[-1] is not None}
        missing_spaces = [s for s in ordered if s not in found]
        if missing_spaces:
            raise SpaceNotFoundError(f"Space not found: {missing_spaces}")
        missing = [(s, d) for s in ordered for d in domains or [] if (s, d) not in registered]
        if missing:
            raise DomainNotFoundError(f"Domain not registered (space, domain): {missing}")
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
        # Domains, topics, entries and Episodes go with it through ON DELETE CASCADE.
        with self._tx() as cur:
            cur.execute(f"DELETE FROM {self.schema}.spaces WHERE id = %s", (space_id,))

    # ---------- domains ----------
    def create_domains(self, space_id: str, domains: list[Domain]) -> list[Domain]:
        if not domains:
            return []
        with self._tx() as cur:
            # Lock, insert, count: the count is a new statement after the lock was granted, so
            # it sees the batches committed before ours; exceeding the cap rolls ours back.
            self._lock_space(cur, space_id)
            added = self._insert_domains(cur, space_id, domains)
            cur.execute(
                f"SELECT count(*) FROM {self.schema}.domains WHERE space_id = %s", (space_id,)
            )
            if cur.fetchone()[0] > MAX_DOMAINS_PER_SPACE:
                raise self._limit_exceeded(space_id)
        return added

    def update_domains(self, space_id: str, updates: list[DomainUpdate]) -> None:
        from psycopg2 import errors

        if not updates:
            return
        rows = ", ".join(["(%s, %s::text, %s::text)"] * len(updates))
        params = [v for u in updates for v in (u.domain_id, u.new_domain, u.description)]
        try:
            with self._tx() as cur:
                cur.execute(
                    f"""UPDATE {self.schema}.domains d
                        SET domain = COALESCE(v.new_domain, d.domain),
                            description = COALESCE(v.description, d.description),
                            update_time = now()
                        FROM (VALUES {rows}) AS v(id, new_domain, description)
                        WHERE d.space_id = %s AND d.id = v.id
                        RETURNING d.id""",
                    [*params, space_id],
                )
                found = {row[0] for row in cur.fetchall()}
                missing = next((u.domain_id for u in updates if u.domain_id not in found), None)
                if missing is not None:  # raised inside the transaction: the batch rolls back
                    raise DomainNotFoundError(f"Domain not found: {missing}", missing)
        except errors.UniqueViolation as e:
            # (space_id, domain) is unique: find the rename that hit it, on this path only.
            names = {d.id: d.domain for d in self.list_domains(space_id)}
            raise rename_conflict(names, updates) from e

    def delete_domains(self, space_id: str, domain_ids: list[str]) -> None:
        from psycopg2 import errors

        if not domain_ids:
            return
        try:
            with self._tx() as cur:
                cur.execute(
                    f"DELETE FROM {self.schema}.domains WHERE space_id = %s AND id = ANY(%s)",
                    (space_id, list(domain_ids)),
                )
        except errors.ForeignKeyViolation as e:
            # topics.domain_id references domains: any referenced domain rejects the batch.
            names = self._domains_in_use(space_id, domain_ids)
            raise DomainInUseError(
                f"Domains still referenced by topics in space {space_id}: {names}", names
            ) from e

    def _domains_in_use(self, space_id: str, domain_ids: list[str]) -> list[str]:
        """Names of the given domains that a topic references, in list order."""
        with self._tx() as cur:
            cur.execute(
                f"""SELECT d.domain FROM {self.schema}.domains d
                    WHERE d.space_id = %s AND d.id = ANY(%s) AND EXISTS (
                        SELECT 1 FROM {self.schema}.topics t
                        WHERE t.space_id = d.space_id AND t.domain_id = d.id)
                    ORDER BY d.create_time, d.domain""",
                (space_id, list(domain_ids)),
            )
            return [row[0] for row in cur.fetchall()]

    def list_domains(self, space_id: str) -> list[Domain]:
        with self._tx() as cur:
            cur.execute(
                f"""SELECT {self._DOMAIN_COLS} FROM {self.schema}.domains
                    WHERE space_id = %s ORDER BY create_time, domain""",
                (space_id,),
            )
            return [self._domain(row) for row in cur.fetchall()]

    # ---------- topic and entry reads ----------
    def list_topics(
        self,
        space_id: str,
        filters: list[TopicFilter] | None = None,
        page: int = 1,
        size: int | None = 10,
        preview_size: int = 5,
    ) -> Page[Topic]:
        params: list[Any] = [space_id]
        where = "t.space_id = %s" + filters_sql(filters, params, TOPIC_TIME_COLUMNS)
        with self._tx() as cur:
            cur.execute(f"SELECT count(*) FROM {self.schema}.topics t WHERE {where}", params)
            total = cur.fetchone()[0]
            cur.execute(
                f"""SELECT {_TOPIC_COLS} FROM {self.schema}.topics t
                    JOIN {self.schema}.domains d ON d.id = t.domain_id
                    WHERE {where} ORDER BY {TOPIC_ORDER} LIMIT %s OFFSET %s""",
                # LIMIT NULL is no limit
                [*params, size, (page - 1) * size if size is not None else 0],
            )
            topics = {row[0]: topic_from_row(row) for row in cur.fetchall()}
            if topics and preview_size > 0:
                # The latest modified entries per type, newest first (timeline too).
                cur.execute(
                    f"""SELECT {_ENTRY_COLS} FROM (
                            SELECT e.*, row_number() OVER (
                                PARTITION BY e.topic_id, e.entry_type ORDER BY {RECENT_ORDER}
                            ) AS rn
                            FROM {self.schema}.project_entries e
                            WHERE e.topic_id = ANY(%s) AND e.status = %s) e
                        WHERE e.rn <= %s
                        ORDER BY e.topic_id, e.entry_type, e.rn""",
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
        where = "e.topic_id = %s AND e.entry_type = %s AND e.status = %s"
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
                JOIN {self.schema}.domains d ON d.id = t.domain_id WHERE t.id = ANY(%s)""",
            (list(topic_ids),),
        )
        topics = {row[0]: topic_from_row(row) for row in cur.fetchall()}
        if topics and with_entries:
            cur.execute(
                f"""SELECT {_ENTRY_COLS} FROM {self.schema}.project_entries e
                    WHERE e.topic_id = ANY(%s) AND e.status = %s ORDER BY e.chat_time, e.id""",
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

    def get_entry(self, entry_id: str) -> AnyEntry | None:
        with self._tx() as cur:
            # A child row id resolves to its decision in the same statement.
            cur.execute(
                f"""SELECT {_ENTRY_COLS} FROM {self.schema}.project_entries e
                    WHERE e.id = (SELECT COALESCE(c.parent_decision_id, c.id)
                                  FROM {self.schema}.project_entries c
                                  WHERE c.id = %s
                                    AND (c.status = %s OR c.parent_decision_id IS NOT NULL))""",
                (entry_id, int(EntryStatus.ACTIVE)),
            )
            rows = cur.fetchall()
            if not rows:
                return None
            (entry,) = entries_from_rows(cur, rows, with_children=True, schema=self.schema)
        return entry

    # ---------- topic writes ----------
    def apply_changes(self, change_set: TopicChangeSet) -> list[TopicChangeResult]:
        with self._tx() as cur:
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
                        RETURNING id, topic_id),
                    conflicts AS (
                        DELETE FROM {self.schema}.project_entries c USING updated
                        WHERE c.parent_decision_id = updated.id AND c.status = %s)
                    SELECT topic_id FROM updated""",
                (content, embedding, decision_id, int(EntryStatus.ACTIVE), expected_update_time,
                 int(EntryStatus.CONFLICT)),
            )  # fmt: skip
            row = cur.fetchone()
            if row is None:
                raise UpdateConflictError(
                    f"Decision {decision_id} changed since {expected_update_time.isoformat()}"
                )
            refresh_topic_ranks(cur, [row[0]], self.schema)  # its open conflicts are gone

    def delete_topics(self, topic_ids: list[str]) -> None:
        if not topic_ids:
            return
        with self._tx() as cur:
            # Entries cascade; episodes.topic_id is set NULL by its foreign key.
            cur.execute(f"DELETE FROM {self.schema}.topics WHERE id = ANY(%s)", (list(topic_ids),))

    def clear_space(self, space_id: str) -> None:
        with self._tx() as cur:
            # FOR UPDATE waits for in-flight write_change_set (FOR KEY SHARE) and Add
            # acceptance (FOR SHARE) on this space; the row also tells a missing space.
            cur.execute(f"SELECT 1 FROM {self.schema}.spaces WHERE id = %s FOR UPDATE", (space_id,))
            if cur.fetchone() is None:
                raise SpaceNotFoundError(f"Space not found: {space_id}")
            # clock_timestamp(), not now(): stamp the moment the clear takes effect, after
            # waiting for in-flight write-backs, so tasks accepted before it are rejected.
            # A new Formation round starts from scratch.
            cur.execute(
                f"""UPDATE {self.schema}.spaces SET clear_time = clock_timestamp(),
                        last_formation_time = NULL, formation_version = formation_version + 1
                    WHERE id = %s""",
                (space_id,),
            )
            cur.execute(f"DELETE FROM {self.schema}.topics WHERE space_id = %s", (space_id,))
            # add_jobs and add_episode_events cascade with the Episodes; messages and Turns
            # belong to the project and may be shared with other spaces, so they stay.
            cur.execute(f"DELETE FROM {self.schema}.episodes WHERE space_id = %s", (space_id,))

    # ---------- search ----------
    @staticmethod
    def _topic_scope(
        space_ids: list[str],
        domains: list[str] | None,
        filters: list[TopicFilter] | None,
    ) -> tuple[str, list[Any]]:
        """Conditions on topic `t` (joined with its domain `d`): in the spaces and domains,
        within the topic time filters."""
        params: list[Any] = [list(space_ids)]
        where = "t.space_id = ANY(%s)"
        if domains:
            where += " AND d.domain = ANY(%s)"
            params.append(list(domains))
        where += filters_sql(filters, params, TOPIC_TIME_COLUMNS)
        return where, params

    def _entry_scope(
        self,
        alias: str,
        space_ids: list[str],
        domains: list[str] | None,
        filters: list[TopicFilter] | None,
    ) -> tuple[str, str, list[Any]]:
        """Joins and conditions keeping entries `alias` in the spaces; their topic `t` and its
        domain `d` are joined only when the domains or the topic time filters need them."""
        joins, where, params = "", f"{alias}.space_id = ANY(%s)", [list(space_ids)]
        if domains or filters:
            joins = f" JOIN {self.schema}.topics t ON t.id = {alias}.topic_id"
        if domains:
            joins += f" JOIN {self.schema}.domains d ON d.id = t.domain_id"
            where += " AND d.domain = ANY(%s)"
            params.append(list(domains))
        where += filters_sql(filters, params, TOPIC_TIME_COLUMNS)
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
        domains: list[str] | None,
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
        where, params = self._topic_scope(space_ids, domains, filters)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_TOPIC_COLS}, {measure} AS measure,
                        %s = ANY(t.conversation_ids) AS in_conversation
                    FROM {self.schema}.topics t
                    JOIN {self.schema}.domains d ON d.id = t.domain_id{terms}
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
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        conversation_id: str | None = None,
    ) -> list[SearchHit]:
        if not space_ids or top_k <= 0:
            return []
        return self._search_topics(
            cur, space_ids, query_vec, domains, filters, top_k, conversation_id
        )

    def search_topics_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_text: str,
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        conversation_id: str | None = None,
    ) -> list[SearchHit]:
        text = query_text.strip()
        if not space_ids or not text or top_k <= 0:
            return []
        return self._search_topics(cur, space_ids, text, domains, filters, top_k, conversation_id)

    def _search_entries(
        self,
        cur: Any | None,
        query: str | list[float],
        space_ids: list[str],
        domains: list[str] | None,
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
        joins, where, scope_params = self._entry_scope("x", space_ids, domains, filters)
        if topic_ids is not None:
            where += " AND x.topic_id = ANY(%s)"
            scope_params.append(list(topic_ids))
        if entry_types is not None:
            where += " AND x.entry_type = ANY(%s)"
            scope_params.append(list(entry_types))
        matches = f"""SELECT COALESCE(x.parent_decision_id, x.id) AS id, x.space_id,
                x.topic_id, {measure} AS measure
            FROM {self.schema}.project_entries x{joins}{terms}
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
            EntryHit(entry=entries[entry_id], score=1 - measure if semantic else measure)
            for _, entry_id, measure in rows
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
        domains: list[str] | None = None,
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
            cur, query_vec, space_ids, domains, filters, top_k, per_topic, topic_ids,
            entry_types, conversation_id,
        )  # fmt: skip

    def search_entries_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str],
        query_text: str,
        *,
        domains: list[str] | None = None,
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
            cur, text, space_ids, domains, filters, top_k, per_topic, topic_ids, entry_types,
            conversation_id,
        )  # fmt: skip

    # ---------- retrieval reads: Episodes, messages, Turns ----------
    # A message or Turn is read through an Episode that is visible: in the given spaces (None:
    # any) and of a topic in the given domains (None or []: any); each one through the first
    # such Episode by space id, then Episode id. clear_space deletes a space's Episodes, so no
    # Episode from before a clear is left to hide.
    def _visible(
        self, space_ids: list[str] | None, domains: list[str] | None = None
    ) -> tuple[str, list[Any]]:
        """Conditions on an Episode `e` joined with its space `s`."""
        where = "TRUE"
        params: list[Any] = []
        if space_ids is not None:
            where += " AND e.space_id = ANY(%s)"
            params.append(list(space_ids))
        if domains:
            where += f""" AND EXISTS (SELECT 1 FROM {self.schema}.topics t
                JOIN {self.schema}.domains d ON d.id = t.domain_id
                WHERE t.id = e.topic_id AND t.space_id = e.space_id AND d.domain = ANY(%s))"""
            params.append(list(domains))
        return where, params

    def _covering_episode(
        self, alias: str, space_ids: list[str] | None, domains: list[str] | None
    ) -> tuple[str, list[Any]]:
        """LATERAL join on `e`: the first visible Episode of the same project and conversation
        that covers message `m` (its message_seq) or Turn `u` (both of its ends)."""
        if alias == "m":
            covers = "m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end"
        else:
            covers = (
                "first_msg.message_seq >= e.message_seq_start "
                "AND last_msg.message_seq <= e.message_seq_end"
            )
        visible, params = self._visible(space_ids, domains)
        return (
            f"""JOIN LATERAL (
                SELECT e.id, e.space_id, e.topic_id
                FROM {self.schema}.episodes e JOIN {self.schema}.spaces s ON s.id = e.space_id
                WHERE s.project_id = {alias}.project_id
                  AND e.conversation_key = {alias}.conversation_key AND {covers} AND {visible}
                ORDER BY e.space_id, e.id LIMIT 1) e ON true""",
            params,
        )

    def _turn_ends(self) -> str:
        """The first and the last message of Turn `u` (turns store only their message ids)."""
        return f"""JOIN {self.schema}.messages first_msg
                ON (first_msg.project_id, first_msg.conversation_key, first_msg.message_id) =
                   (u.project_id, u.conversation_key, u.message_ids[1])
            JOIN {self.schema}.messages last_msg
                ON (last_msg.project_id, last_msg.conversation_key, last_msg.message_id) =
                   (u.project_id, u.conversation_key, u.message_ids[cardinality(u.message_ids)])"""

    def _search_episodes(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query: str | list[float],
        domains: list[str] | None,
        top_k: int,
    ) -> list[EpisodeHit]:
        semantic = not isinstance(query, str)
        if semantic:
            measure, terms, head = "e.embedding <=> %s::vector", "", [_vector_text(query)]
            match, order = "e.embedding IS NOT NULL", "ASC"
        else:
            measure, head = "ts_rank_cd(e.search_tsv, q.value)", [self._ts_config, query]
            terms = f" CROSS JOIN (SELECT {_ANY_TERMS}) AS q(value)"
            match, order = "e.search_tsv @@ q.value", "DESC"
        visible, params = self._visible(space_ids, domains)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_EPISODE_COLS}, {measure} AS measure
                    FROM {self.schema}.episodes e
                    JOIN {self.schema}.spaces s ON s.id = e.space_id{terms}
                    WHERE e.episode_summary <> '' AND {match} AND {visible}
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
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[EpisodeHit]:
        if not query_text.strip() or top_k <= 0:
            return []
        return self._search_episodes(cur, space_ids, query_text, domains, top_k)

    def search_episodes_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_vec: list[float],
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[EpisodeHit]:
        if top_k <= 0:
            return []
        return self._search_episodes(cur, space_ids, query_vec, domains, top_k)

    def search_messages_by_fulltext(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_text: str,
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[MessageHit]:
        if not query_text.strip() or top_k <= 0:
            return []
        covering, params = self._covering_episode("m", space_ids, domains)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_MESSAGE_COLS}, ts_rank_cd(m.search_tsv, q.value) AS measure
                    FROM {self.schema}.messages m
                    CROSS JOIN (SELECT {_ANY_TERMS}) AS q(value)
                    {covering}
                    WHERE m.role <> 'system' AND m.search_tsv @@ q.value
                    ORDER BY measure DESC, m.message_id, e.space_id, m.conversation_key
                    LIMIT %s""",
                [self._ts_config, query_text, *params, top_k],
            )
            rows = cur.fetchall()
        return [MessageHit(**_message(row[:-1]), score=row[-1]) for row in rows]

    def search_turns_by_embedding(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        query_vec: list[float],
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[TurnHit]:
        if top_k <= 0:
            return []
        covering, params = self._covering_episode("u", space_ids, domains)
        projects, project_params = "", []
        if space_ids is not None:
            # Implied by the covering Episode; it skips the Turns of other projects early.
            projects = f""" AND u.project_id IN (
                SELECT project_id FROM {self.schema}.spaces WHERE id = ANY(%s))"""
            project_params = [list(space_ids)]
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_TURN_COLS}, u.embedding <=> %s::vector AS measure
                    FROM {self.schema}.turns u {self._turn_ends()}
                    {covering}
                    WHERE u.embedding IS NOT NULL{projects}
                    ORDER BY measure, u.turn_id, e.space_id, u.conversation_key LIMIT %s""",
                [_vector_text(query_vec), *params, *project_params, top_k],
            )
            rows = cur.fetchall()
        return [TurnHit(**_turn(row[:-1]), score=1 - row[-1]) for row in rows]

    def get_messages_by_ids(
        self,
        cur: Any | None,
        space_ids: list[str] | None,
        domains: list[str] | None,
        pairs: list[tuple[str, str]],
    ) -> list[EvidenceMessage]:
        if not pairs:
            return []
        visible, params = self._visible(space_ids, domains)
        with self._cursor(cur) as cur:
            cur.execute(
                f"""SELECT {_MESSAGE_COLS}
                    FROM unnest(%s::text[], %s::text[]) WITH ORDINALITY
                        AS hit(episode_id, message_id, n)
                    JOIN {self.schema}.episodes e ON e.id = hit.episode_id
                    JOIN {self.schema}.spaces s ON s.id = e.space_id
                    JOIN {self.schema}.messages m ON m.project_id = s.project_id
                        AND m.conversation_key = e.conversation_key
                        AND m.message_id = hit.message_id
                        AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
                    WHERE m.role <> 'system' AND {visible}
                    ORDER BY hit.n""",
                [[p[0] for p in pairs], [p[1] for p in pairs], *params],
            )
            return [EvidenceMessage(**_message(row)) for row in cur.fetchall()]

    # Episodes of one space and conversation do not overlap, and a space belongs to one
    # project: an Episode or message id matches at most one row per (space, conversation).
    # A Turn whose message_ids are out of order can lie in several Episodes (find_turn).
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

    def find_message(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[EvidenceMessage]:
        visible, params = self._visible(space_ids)
        if conversation_key is not None:
            visible += " AND m.conversation_key = %s"
            params.append(conversation_key)
        with self._tx() as cur:
            cur.execute(
                f"""SELECT {_MESSAGE_COLS} FROM {self.schema}.messages m
                    JOIN {self.schema}.episodes e ON e.conversation_key = m.conversation_key
                        AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end
                    JOIN {self.schema}.spaces s
                        ON s.id = e.space_id AND s.project_id = m.project_id
                    WHERE m.message_id = %s AND m.role <> 'system' AND {visible}
                    ORDER BY e.space_id, m.conversation_key LIMIT 2""",
                [memory_id, *params],
            )
            return [EvidenceMessage(**_message(row)) for row in cur.fetchall()]

    def find_turn(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
    ) -> list[EvidenceTurn]:
        visible, params = self._visible(space_ids)
        if conversation_key is not None:
            visible += " AND u.conversation_key = %s"
            params.append(conversation_key)
        with self._tx() as cur:
            cur.execute(
                f"""SELECT DISTINCT ON (e.space_id, u.conversation_key) {_TURN_COLS}
                    FROM {self.schema}.turns u {self._turn_ends()}
                    JOIN {self.schema}.episodes e ON e.conversation_key = u.conversation_key
                        AND first_msg.message_seq >= e.message_seq_start
                        AND last_msg.message_seq <= e.message_seq_end
                    JOIN {self.schema}.spaces s
                        ON s.id = e.space_id AND s.project_id = u.project_id
                    WHERE u.turn_id = %s AND {visible}
                    ORDER BY e.space_id, u.conversation_key, e.id LIMIT 2""",
                [memory_id, *params],
            )
            return [EvidenceTurn(**_turn(row)) for row in cur.fetchall()]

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
        fields = ", ".join(f"page.{name}" for name in _CONVERSATION_FIELDS)
        with self._tx() as cur:
            # One statement: the number of projects the visible messages (any role) belong
            # to, joined with the page; a single row of NULLs when the page is empty.
            cur.execute(
                f"""WITH visible AS (
                        SELECT m.* FROM {self.schema}.messages m
                        WHERE m.conversation_key = %s AND EXISTS ({covered})),
                    page AS (
                        SELECT * FROM visible WHERE role IN ('user', 'assistant', 'tool')
                        ORDER BY message_seq DESC LIMIT %s)
                    SELECT n.projects, {fields}
                    FROM (SELECT count(DISTINCT project_id) AS projects FROM visible) n
                    LEFT JOIN page ON true
                    ORDER BY page.message_seq""",
                [conversation_key, *params, limit],
            )
            rows = cur.fetchall()
        if rows[0][0] > 1:
            raise AmbiguousConversationError(
                f"Conversation {conversation_key} is visible in more than one project"
            )
        return [
            ConversationMessage.model_validate(
                dict(zip(_CONVERSATION_FIELDS, row[1:], strict=True))
            )
            for row in rows
            if row[1] is not None
        ]
