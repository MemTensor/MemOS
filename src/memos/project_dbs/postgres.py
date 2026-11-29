"""PostgreSQL + pgvector implementation of project memory storage.

Module-level API shared with the Add plugin, which installs and writes the same schema:
SCHEMA, INIT_SQL, _INIT_LOCK_KEY, render_ddl, required_extensions, install_schema and
write_change_set (runs in the caller's transaction).

PostgresProjectDB writes its queries against the default schema project_memory and moves
them to config.schema_name with postgres_rows.qualify (see _q).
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
    SpaceNotFoundError,
    UpdateConflictError,
)
from memos.project_dbs.item import (
    AnyEntry,
    ConversationMessage,
    Decision,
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
from memos.project_dbs.postgres_migration import is_legacy_layout, migrate_legacy_layout
from memos.project_dbs.postgres_rows import (
    _ENTRY_COLS,
    _TOPIC_COLS,
    DISPLAY_ORDER,
    ENTRY_TIME_COLUMNS,
    RECENT_ORDER,
    SCHEMA,
    TOPIC_ORDER,
    TOPIC_TIME_COLUMNS,
    attach_entries,
    entries_from_rows,
    filters_sql,
    load_entries_by_id,
    qualify,
    topic_from_row,
)
from memos.project_dbs.postgres_writer import tuple_cursor, write_change_set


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
# Candidate rows fetched per search_entries call before folding into topics.
_ENTRY_CANDIDATES_MIN = 200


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
    Returns "created", "migrated" or "current"."""
    with tuple_cursor(cursor) as cur:
        cur.execute("SELECT to_regclass(%s)", (f"{schema}.project_entries",))
        if cur.fetchone()[0] is None:
            cur.execute(ddl)
            return "created"
        if is_legacy_layout(cur, schema):
            migrate_legacy_layout(cur, ddl, schema)
            return "migrated"
        cur.execute("SELECT to_regclass(%s)", (f"{schema}.turns",))
        if cur.fetchone()[0] is None:
            cur.execute(ddl)
            return "updated"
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


# ---------- retrieval reads of Add's rows: Episodes, messages, Turns ----------
# A message or Turn is visible only through an Episode of the scope: the spaces (None: any),
# the domain of the Episode's topic (None or []: any) and Episodes created after the space
# clear_time. These queries take named (pyformat) parameters.
_EV_SPACE = "(%(spaces)s::text[] IS NULL OR s.id = ANY(%(spaces)s))"
_EV_DOMAIN = "(cardinality(%(domains)s::text[]) = 0 OR d.domain = ANY(%(domains)s))"
_EV_EPISODES = f"""FROM {SCHEMA}.episodes e JOIN {SCHEMA}.spaces s ON s.id = e.space_id
    LEFT JOIN {SCHEMA}.topics t ON t.id = e.topic_id AND t.space_id = e.space_id
    LEFT JOIN {SCHEMA}.domains d ON d.id = t.domain_id"""
_EV_LIVE = "(s.clear_time IS NULL OR e.create_time > s.clear_time)"
_EV_SCOPE = f"{_EV_SPACE} AND {_EV_DOMAIN} AND {_EV_LIVE}"
_EV_MESSAGES = f""" JOIN {SCHEMA}.messages m ON m.project_id = s.project_id
    AND m.conversation_key = e.conversation_key
    AND m.msg_seq BETWEEN e.message_seq_start AND e.message_seq_end"""
_EV_TURN_ENDS = f"""JOIN {SCHEMA}.messages first_msg
        ON (first_msg.project_id, first_msg.conversation_key, first_msg.message_id) =
           (u.project_id, u.conversation_key, u.msg_ids[1])
    JOIN {SCHEMA}.messages last_msg
        ON (last_msg.project_id, last_msg.conversation_key, last_msg.message_id) =
           (u.project_id, u.conversation_key, u.msg_ids[cardinality(u.msg_ids)])"""
# Both ends of the ordered Turn must be inside the Episode.
_EV_TURNS = f""" JOIN {SCHEMA}.turns u ON u.project_id = s.project_id
    AND u.conversation_key = e.conversation_key
    {_EV_TURN_ENDS}
    AND first_msg.msg_seq >= e.message_seq_start AND last_msg.msg_seq <= e.message_seq_end"""
# Any query term matches: plainto_tsquery ANDs the terms, so turn & into |.
_EV_TS_QUERY = (
    "replace(plainto_tsquery(%(config)s::regconfig, %(query)s)::text, ' & ', ' | ')::tsquery"
)
_EPISODE_FIELDS = ("id", "space_id", "conversation_key", "message_seq_start", "message_seq_end",
                   "previous_episode_id", "topic_id", "episode_summary", "first_chat_time",
                   "last_chat_time", "create_time")  # fmt: skip
_EPISODE_COLS = ", ".join(f"e.{name}" for name in _EPISODE_FIELDS)
# `id` and `conversation_id` are the names the ORDER BY of the ranked reads uses.
_MESSAGE_COLS = """m.message_id AS id, m.conversation_key AS conversation_id, e.space_id,
    e.id AS episode_id, e.topic_id, m.content, m.role, m.role_id, m.role_name, m.agent_id,
    m.tool_calls, m.tool_call_id, m.chat_time, m.task_id"""
_MESSAGE_FIELDS = ("message_id", "conversation_key", "space_id", "episode_id", "topic_id",
                   "content", "role", "role_id", "role_name", "agent_id", "tool_calls",
                   "tool_call_id", "chat_time", "task_id")  # fmt: skip
_TURN_COLS = """u.turn_id AS id, u.conversation_key AS conversation_id, u.project_id,
    u.msg_ids, u.content, e.space_id, e.id AS episode_id, e.topic_id"""
_FIND = {
    "episode": (_EPISODE_COLS, "", "e.id = %(id)s AND e.episode_summary <> ''"),
    "message": (_MESSAGE_COLS, _EV_MESSAGES, "m.message_id = %(id)s AND m.role <> 'system'"),
    "turn": (_TURN_COLS, _EV_TURNS, "u.turn_id = %(id)s"),
}
_CONVERSATION_FIELDS = ("message_id", "role", "content", "chat_time", "role_id", "role_name",
                        "tool_calls", "tool_call_id", "msg_seq")  # fmt: skip


def _episode(row: tuple) -> Episode:
    return Episode.model_validate(dict(zip(_EPISODE_FIELDS, row, strict=True)))


def _message(row: tuple) -> dict:
    return dict(zip(_MESSAGE_FIELDS, row, strict=True))


def _turn(row: tuple) -> dict:
    turn_id, conversation_key, project_id, msg_ids, content, space_id, episode_id, topic_id = row
    return {
        "turn": Turn(project_id=project_id, conversation_key=conversation_key, turn_id=turn_id,
                     msg_ids=list(msg_ids), content=content),
        "space_id": space_id,
        "episode_id": episode_id,
        "topic_id": topic_id,
    }  # fmt: skip


def _vector_text(query_vec: list[float]) -> str:
    """A query vector as JSON text, the way retrieval sends it."""
    return json.dumps([float(x) for x in query_vec], allow_nan=False)


def _evidence_source(kind: str) -> str:
    """One visible Episode per message / Turn (lowest space id, then Episode id), chosen
    before rank and LIMIT. A Turn needs its whole interval, a message its own msg_seq."""
    if kind == "message":
        source, alias = f"FROM {SCHEMA}.messages m", "m"
        bounds = "m.msg_seq BETWEEN e.message_seq_start AND e.message_seq_end"
    else:
        source, alias = f"FROM {SCHEMA}.turns u {_EV_TURN_ENDS}", "u"
        bounds = (
            "first_msg.msg_seq >= e.message_seq_start AND last_msg.msg_seq <= e.message_seq_end"
        )
    return f"""{source} JOIN LATERAL (
        SELECT e.id, e.topic_id, e.space_id {_EV_EPISODES}
        WHERE {_EV_SCOPE} AND s.project_id = {alias}.project_id
          AND e.conversation_key = {alias}.conversation_key AND {bounds}
        ORDER BY e.space_id, e.id LIMIT 1) e ON true"""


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

    def _q(self, sql: str) -> str:
        """`sql`, written against project_memory, moved to the configured schema."""
        return qualify(sql, self.schema)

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
            self._q(f"SELECT 1 FROM {SCHEMA}.spaces WHERE id = %s FOR NO KEY UPDATE"), (space_id,)
        )

    def _insert_domains(self, cur: Any, space_id: str, domains: list[Domain]) -> list[Domain]:
        """Insert in one statement and return the newly registered rows, in insert order;
        existing names are skipped. A missing space is SpaceNotFoundError (foreign key)."""
        from psycopg2 import errors
        from psycopg2.extras import execute_values

        try:
            rows = execute_values(
                cur,
                self._q(
                    f"""INSERT INTO {SCHEMA}.domains (id, space_id, domain, description)
                    VALUES %s ON CONFLICT (space_id, domain) DO NOTHING
                    RETURNING {self._DOMAIN_COLS}"""
                ),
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
    ) -> Space:
        space_id = str(uuid.uuid4())
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""INSERT INTO {SCHEMA}.spaces (id, project_id, space_name, instructions)
                    VALUES (%s, %s, %s, %s) RETURNING {self._SPACE_COLS}"""
                ),
                (space_id, project_id, space_name, instructions or None),
            )
            space = self._space(cur.fetchone())
            # The space is not visible to others yet, so the inserted rows are all its domains.
            space.domains = self._insert_domains(cur, space_id, domains) if domains else []
            if len(space.domains) > MAX_DOMAINS_PER_SPACE:
                raise self._limit_exceeded(space_id)  # rolls the space back too
        return space

    def assert_spaces(self, space_ids: list[str], domains: list[str] | None = None) -> list[Space]:
        ordered = list(dict.fromkeys(space_ids))
        if not ordered:
            return []
        with self._tx() as cur:
            cur.execute(
                self._q(f"SELECT {self._SPACE_COLS} FROM {SCHEMA}.spaces WHERE id = ANY(%s)"),
                (ordered,),
            )
            found = {row[0]: self._space(row) for row in cur.fetchall()}
            registered: set = set()
            if domains:
                cur.execute(
                    self._q(
                        f"""SELECT space_id, domain FROM {SCHEMA}.domains
                        WHERE space_id = ANY(%s) AND domain = ANY(%s)"""
                    ),
                    (ordered, list(domains)),
                )
                registered = set(cur.fetchall())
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
                self._q(f"UPDATE {SCHEMA}.spaces SET {', '.join(sets)} WHERE id = %s"),
                [*params, space_id],
            )

    def delete_space(self, space_id: str) -> None:
        # Domains, topics, entries and Episodes go with it through ON DELETE CASCADE.
        with self._tx() as cur:
            cur.execute(self._q(f"DELETE FROM {SCHEMA}.spaces WHERE id = %s"), (space_id,))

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
                self._q(f"SELECT count(*) FROM {SCHEMA}.domains WHERE space_id = %s"), (space_id,)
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
                    self._q(
                        f"""UPDATE {SCHEMA}.domains d
                        SET domain = COALESCE(v.new_domain, d.domain),
                            description = COALESCE(v.description, d.description),
                            update_time = now()
                        FROM (VALUES {rows}) AS v(id, new_domain, description)
                        WHERE d.space_id = %s AND d.id = v.id
                        RETURNING d.id"""
                    ),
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
                    self._q(f"DELETE FROM {SCHEMA}.domains WHERE space_id = %s AND id = ANY(%s)"),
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
                self._q(
                    f"""SELECT d.domain FROM {SCHEMA}.domains d
                    WHERE d.space_id = %s AND d.id = ANY(%s) AND EXISTS (
                        SELECT 1 FROM {SCHEMA}.topics t
                        WHERE t.space_id = d.space_id AND t.domain_id = d.id)
                    ORDER BY d.create_time, d.domain"""
                ),
                (space_id, list(domain_ids)),
            )
            return [row[0] for row in cur.fetchall()]

    def list_domains(self, space_id: str) -> list[Domain]:
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""SELECT {self._DOMAIN_COLS} FROM {SCHEMA}.domains
                    WHERE space_id = %s ORDER BY create_time, domain"""
                ),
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
            cur.execute(self._q(f"SELECT count(*) FROM {SCHEMA}.topics t WHERE {where}"), params)
            total = cur.fetchone()[0]
            cur.execute(
                self._q(
                    f"""SELECT {_TOPIC_COLS} FROM {SCHEMA}.topics t
                    JOIN {SCHEMA}.domains d ON d.id = t.domain_id
                    WHERE {where} ORDER BY {TOPIC_ORDER} LIMIT %s OFFSET %s"""
                ),
                # LIMIT NULL is no limit
                [*params, size, (page - 1) * size if size is not None else 0],
            )
            topics = {row[0]: topic_from_row(row) for row in cur.fetchall()}
            if topics and preview_size > 0:
                # The latest modified entries per type, newest first (timeline too).
                cur.execute(
                    self._q(
                        f"""SELECT {_ENTRY_COLS} FROM (
                            SELECT e.*, row_number() OVER (
                                PARTITION BY e.topic_id, e.entry_type ORDER BY {RECENT_ORDER}
                            ) AS rn
                            FROM {SCHEMA}.project_entries e
                            WHERE e.topic_id = ANY(%s) AND e.status = %s) e
                        WHERE e.rn <= %s
                        ORDER BY e.topic_id, e.entry_type, e.rn"""
                    ),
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
                self._q(f"SELECT count(*) FROM {SCHEMA}.project_entries e WHERE {where}"), params
            )
            total = cur.fetchone()[0]
            cur.execute(
                self._q(
                    f"""SELECT {_ENTRY_COLS} FROM {SCHEMA}.project_entries e WHERE {where}
                    ORDER BY {RECENT_ORDER} LIMIT %s OFFSET %s"""
                ),
                [*params, size, (page - 1) * size],
            )
            items = entries_from_rows(cur, cur.fetchall(), with_children=True, schema=self.schema)
        return Page[AnyEntry](items=items, total=total, page=page, size=size)

    def _topics_by_id(self, cur: Any, topic_ids: list[str], with_entries: bool) -> dict:
        cur.execute(
            self._q(
                f"""SELECT {_TOPIC_COLS} FROM {SCHEMA}.topics t
                JOIN {SCHEMA}.domains d ON d.id = t.domain_id WHERE t.id = ANY(%s)"""
            ),
            (list(topic_ids),),
        )
        topics = {row[0]: topic_from_row(row) for row in cur.fetchall()}
        if topics and with_entries:
            cur.execute(
                self._q(
                    f"""SELECT {_ENTRY_COLS} FROM {SCHEMA}.project_entries e
                    WHERE e.topic_id = ANY(%s) AND e.status = %s ORDER BY {DISPLAY_ORDER}"""
                ),
                (list(topics), int(EntryStatus.ACTIVE)),
            )
            attach_entries(
                topics,
                entries_from_rows(cur, cur.fetchall(), with_children=True, schema=self.schema),
            )
        return topics

    def get_topics_detail(self, topic_ids: list[str], with_entries: bool = True) -> list[Topic]:
        if not topic_ids:
            return []
        with self._tx() as cur:
            topics = self._topics_by_id(cur, topic_ids, with_entries)
        return [topics[i] for i in dict.fromkeys(topic_ids) if i in topics]

    def get_entry(self, entry_id: str) -> AnyEntry | None:
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""SELECT COALESCE(parent_decision_id, id) FROM {SCHEMA}.project_entries
                    WHERE id = %s"""
                ),
                (entry_id,),
            )
            row = cur.fetchone()
            if row is None:
                return None
            return load_entries_by_id(cur, [row[0]], self.schema).get(row[0])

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
    ) -> Decision:
        if expected_update_time.tzinfo is None:
            raise ValueError("expected_update_time must be timezone-aware")
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""UPDATE {SCHEMA}.project_entries SET content = %s,
                        embedding = %s::vector, version = version + 1,
                        update_time = clock_timestamp()
                    WHERE id = %s AND entry_type = 'decision' AND status = %s
                      AND update_time = %s
                    RETURNING topic_id"""
                ),
                (content, embedding, decision_id, int(EntryStatus.ACTIVE), expected_update_time),
            )
            if cur.fetchone() is None:
                raise UpdateConflictError(
                    f"Decision {decision_id} changed since {expected_update_time.isoformat()}"
                )
            cur.execute(
                self._q(
                    f"""DELETE FROM {SCHEMA}.project_entries
                    WHERE parent_decision_id = %s AND status = %s"""
                ),
                (decision_id, int(EntryStatus.CONFLICT)),
            )
            return load_entries_by_id(cur, [decision_id], self.schema)[decision_id]

    def delete_topics(self, topic_ids: list[str]) -> None:
        if not topic_ids:
            return
        with self._tx() as cur:
            # Entries cascade; episodes.topic_id is set NULL by its foreign key.
            cur.execute(
                self._q(f"DELETE FROM {SCHEMA}.topics WHERE id = ANY(%s)"), (list(topic_ids),)
            )

    def clear_space(self, space_id: str) -> int:
        with self._tx() as cur:
            # FOR UPDATE waits for in-flight write_change_set (FOR KEY SHARE) on this space.
            cur.execute(
                self._q(f"SELECT 1 FROM {SCHEMA}.spaces WHERE id = %s FOR UPDATE"), (space_id,)
            )
            if cur.fetchone() is None:
                raise SpaceNotFoundError(f"Space not found: {space_id}")
            # clock_timestamp(), not now(): stamp the moment the clear takes effect, after
            # waiting for in-flight write-backs, so tasks accepted meanwhile are rejected.
            cur.execute(
                self._q(f"UPDATE {SCHEMA}.spaces SET clear_time = clock_timestamp() WHERE id = %s"),
                (space_id,),
            )
            cur.execute(self._q(f"DELETE FROM {SCHEMA}.topics WHERE space_id = %s"), (space_id,))
            return cur.rowcount

    # ---------- search ----------
    @staticmethod
    def _recall_filter(
        space_ids: list[str], domains: list[str] | None, filters: list[TopicFilter] | None
    ) -> tuple[str, list[Any]]:
        params: list[Any] = [list(space_ids)]
        where = "t.space_id = ANY(%s)"
        if domains:
            where += " AND d.domain = ANY(%s)"
            params.append(list(domains))
        where += filters_sql(filters, params, TOPIC_TIME_COLUMNS)
        return where, params

    # Any query term matches: plainto_tsquery ANDs the terms, so turn & into |.
    _ANY_TERM_QUERY = f"replace(plainto_tsquery('{SCHEMA}.zh', %s)::text, ' & ', ' | ')::tsquery"

    def search_topics_by_embedding(
        self,
        space_ids: list[str],
        query_vec: list[float],
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
    ) -> list[SearchHit]:
        if not space_ids or top_k <= 0:
            return []
        where, params = self._recall_filter(space_ids, domains, filters)
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""SELECT {_TOPIC_COLS}, t.embedding <=> %s::vector AS distance
                    FROM {SCHEMA}.topics t JOIN {SCHEMA}.domains d ON d.id = t.domain_id
                    WHERE {where} AND t.embedding IS NOT NULL
                    ORDER BY distance, t.id COLLATE "C" LIMIT %s"""
                ),
                [query_vec, *params, top_k],
            )
            return [
                SearchHit(topic=topic_from_row(row[:-1]), score=1.0 - row[-1])
                for row in cur.fetchall()
            ]

    def search_topics_by_fulltext(
        self,
        space_ids: list[str],
        query_text: str,
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
    ) -> list[SearchHit]:
        text = query_text.strip()
        if not space_ids or not text or top_k <= 0:
            return []
        where, params = self._recall_filter(space_ids, domains, filters)
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""SELECT {_TOPIC_COLS}, ts_rank(t.search_tsv, q.value) AS rank
                    FROM {SCHEMA}.topics t JOIN {SCHEMA}.domains d ON d.id = t.domain_id
                    CROSS JOIN (SELECT {self._ANY_TERM_QUERY}) AS q(value)
                    WHERE {where} AND t.search_tsv @@ q.value
                    ORDER BY rank DESC, t.id COLLATE "C" LIMIT %s"""
                ),
                [text, *params, top_k],
            )
            return [
                SearchHit(topic=topic_from_row(row[:-1]), score=row[-1]) for row in cur.fetchall()
            ]

    def _search_entries(
        self,
        score_sql: str,
        score_params: list[Any],
        match_sql: str,
        match_params: list[Any],
        space_ids: list[str],
        domains: list[str] | None,
        filters: list[TopicFilter] | None,
        top_k: int,
        per_topic: int,
    ) -> list[EntryHit]:
        """Fold candidate rows into their decisions (best score), keep the top_k topics by
        their best entry and at most per_topic entries each."""
        where, params = self._recall_filter(space_ids, domains, filters)
        limit = max(_ENTRY_CANDIDATES_MIN, top_k * per_topic * 4)
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""SELECT COALESCE(e.parent_decision_id, e.id), e.topic_id,
                        {score_sql} AS score
                    FROM {SCHEMA}.project_entries e
                    JOIN {SCHEMA}.topics t ON t.id = e.topic_id
                    JOIN {SCHEMA}.domains d ON d.id = t.domain_id
                    WHERE {where} AND {match_sql}
                      AND (e.entry_type = 'decision' OR e.status = %s)
                    ORDER BY score DESC, e.id COLLATE "C" LIMIT %s"""
                ),
                [*score_params, *params, *match_params, int(EntryStatus.ACTIVE), limit],
            )
            best: dict[str, tuple[str, float]] = {}
            for entry_id, topic_id, score in cur.fetchall():
                if entry_id not in best or score > best[entry_id][1]:
                    best[entry_id] = (topic_id, float(score))
            per: dict[str, list[tuple[str, float]]] = {}
            for entry_id, (topic_id, score) in best.items():
                per.setdefault(topic_id, []).append((entry_id, score))
            ranked = sorted(per.items(), key=lambda kv: (-max(s for _, s in kv[1]), kv[0]))
            chosen = [
                (entry_id, score)
                for _, items in ranked[:top_k]
                for entry_id, score in sorted(items, key=lambda x: (-x[1], x[0]))[:per_topic]
            ]
            entries = load_entries_by_id(cur, [entry_id for entry_id, _ in chosen], self.schema)
        return [EntryHit(entry=entries[i], score=s) for i, s in chosen if i in entries]

    def _search_entries_in_topics(
        self,
        semantic: bool,
        query: Any,
        topic_ids: list[str],
        space_ids: list[str],
        domains: list[str] | None,
        filters: list[TopicFilter] | None,
        per_topic: int,
    ) -> list[EntryHit]:
        """The entry stage of retrieval (RetrievalStore._topics with per_topic): ACTIVE
        entries and decision child rows of the given topics, a child folded into its
        decision, the best measure per (topic, entry), at most per_topic entries per topic.
        Rows, measures and order are those of that query; scores are ts_rank_cd, or
        1 - cosine distance for vectors."""
        if semantic:  # the distance itself keeps the ordering indexable, as in the store
            measure, order = "x.embedding <=> %(vector)s::vector", "ASC"
            condition, terms = "x.embedding IS NOT NULL", ""
        else:
            measure, condition, order = "ts_rank_cd(x.search_tsv, q)", "x.search_tsv @@ q", "DESC"
            terms = (
                " CROSS JOIN (SELECT replace(plainto_tsquery(%(config)s::regconfig, %(query)s)"
                "::text, ' & ', ' | ')::tsquery AS q) query_terms"
            )
        scope, scope_params = self._recall_filter(space_ids, domains, filters)
        names = [f"scope{i}" for i in range(len(scope_params))]
        scope = scope.replace("%s", "%({})s").format(*names)
        params = {
            **dict(zip(names, scope_params, strict=True)),
            "ids": list(topic_ids),
            "k": per_topic,
            "query": None if semantic else query,
            "vector": query if semantic else None,
            "config": f"{self.schema}.zh",
        }
        matches = f"""SELECT COALESCE(x.parent_decision_id, x.id) AS id, t.space_id,
                t.id AS topic_id, {measure} AS measure
            FROM {SCHEMA}.topics t JOIN {SCHEMA}.spaces s ON s.id = t.space_id
            JOIN {SCHEMA}.domains d ON d.id = t.domain_id
            JOIN {SCHEMA}.project_entries x ON x.topic_id = t.id{terms}
            WHERE t.id = ANY(%(ids)s) AND (x.status = 0 OR x.parent_decision_id IS NOT NULL)
              AND {scope} AND {condition}"""
        best = f"""SELECT DISTINCT ON (topic_id, id) * FROM ({matches}) matches
            ORDER BY topic_id, id, measure {order}"""
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""SELECT topic_id, id, measure FROM (
                        SELECT scored.*, row_number() OVER (
                            PARTITION BY topic_id ORDER BY measure {order}, id) AS position
                        FROM ({best}) scored) ranked
                    WHERE position <= %(k)s
                    ORDER BY measure {order}, id, space_id"""
                ),
                params,
            )
            rows = cur.fetchall()
            entries = load_entries_by_id(cur, [row[1] for row in rows], self.schema)
        return [
            EntryHit(entry=entries[entry_id], score=1 - measure if semantic else measure)
            for _, entry_id, measure in rows
            if entry_id in entries
        ]

    def search_entries_by_embedding(
        self,
        space_ids: list[str],
        query_vec: list[float],
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        per_topic: int = 6,
        topic_ids: list[str] | None = None,
    ) -> list[EntryHit]:
        if not space_ids or per_topic <= 0:
            return []
        if topic_ids is not None:
            if not topic_ids:
                return []
            return self._search_entries_in_topics(
                True, query_vec, topic_ids, space_ids, domains, filters, per_topic
            )
        if top_k <= 0:
            return []
        return self._search_entries(
            "1 - (e.embedding <=> %s::vector)",
            [query_vec],
            "e.embedding IS NOT NULL",
            [],
            space_ids,
            domains,
            filters,
            top_k,
            per_topic,
        )

    def search_entries_by_fulltext(
        self,
        space_ids: list[str],
        query_text: str,
        domains: list[str] | None = None,
        filters: list[TopicFilter] | None = None,
        top_k: int = 20,
        per_topic: int = 6,
        topic_ids: list[str] | None = None,
    ) -> list[EntryHit]:
        text = query_text.strip()
        if not space_ids or not text or per_topic <= 0:
            return []
        if topic_ids is not None:
            if not topic_ids:
                return []
            return self._search_entries_in_topics(
                False, query_text, topic_ids, space_ids, domains, filters, per_topic
            )
        if top_k <= 0:
            return []
        query = self._ANY_TERM_QUERY
        return self._search_entries(
            f"ts_rank(e.search_tsv, {query})",
            [text],
            f"e.search_tsv @@ {query}",
            [text],
            space_ids,
            domains,
            filters,
            top_k,
            per_topic,
        )

    # ---------- retrieval reads: Episodes, messages, Turns ----------
    def _evidence_params(self, space_ids: list[str] | None, domains: list[str] | None) -> dict:
        return {
            "spaces": None if space_ids is None else list(space_ids),
            "domains": list(domains or []),
            "config": f"{self.schema}.zh",
        }

    def _ranked_evidence(
        self, cur: Any, fields: str, source: str, where: str, params: dict, alias: str,
        *, semantic: bool,
    ) -> list[tuple]:  # fmt: skip
        """Rows plus their raw measure (ts_rank_cd; cosine distance for vectors) last, best
        first, then id, space id (and conversation for messages and Turns), at most k."""
        if semantic:  # the distance itself keeps the ordering indexable
            measure = f"{alias}.embedding <=> %(vector)s::vector"
            condition = f"{alias}.embedding IS NOT NULL"
            order = "ASC"
        else:
            measure = f"ts_rank_cd({alias}.search_tsv, q)"
            source += f" CROSS JOIN (SELECT {_EV_TS_QUERY} AS q) query_terms"
            condition = f"{alias}.search_tsv @@ q"
            order = "DESC"
        tie = ", conversation_id" if alias in {"u", "m"} else ""
        cur.execute(
            self._q(
                f"""SELECT {fields}, {measure} AS measure {source} WHERE {where} AND {condition}
                    ORDER BY measure {order}, id, space_id{tie} LIMIT %(k)s"""
            ),
            params,
        )
        return cur.fetchall()

    def _search_episodes(
        self, space_ids: list[str] | None, query: str | list[float],
        domains: list[str] | None, top_k: int, semantic: bool,
    ) -> list[EpisodeHit]:  # fmt: skip
        params = {**self._evidence_params(space_ids, domains), "k": top_k}
        if semantic:
            params["vector"] = _vector_text(query)
        else:
            params["query"] = query
        where = f"{_EV_SCOPE} AND e.episode_summary <> ''"
        with self._tx() as cur:
            rows = self._ranked_evidence(
                cur, _EPISODE_COLS, _EV_EPISODES, where, params, "e", semantic=semantic
            )
        return [
            EpisodeHit(episode=_episode(r[:-1]), score=1 - r[-1] if semantic else r[-1])
            for r in rows
        ]

    def search_episodes_by_fulltext(
        self,
        space_ids: list[str] | None,
        query_text: str,
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[EpisodeHit]:
        if not query_text.strip() or top_k <= 0:
            return []
        return self._search_episodes(space_ids, query_text, domains, top_k, False)

    def search_episodes_by_embedding(
        self,
        space_ids: list[str] | None,
        query_vec: list[float],
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[EpisodeHit]:
        if top_k <= 0:
            return []
        return self._search_episodes(space_ids, query_vec, domains, top_k, True)

    def search_messages_by_fulltext(
        self,
        space_ids: list[str] | None,
        query_text: str,
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[MessageHit]:
        if not query_text.strip() or top_k <= 0:
            return []
        params = {**self._evidence_params(space_ids, domains), "k": top_k, "query": query_text}
        with self._tx() as cur:
            rows = self._ranked_evidence(
                cur, _MESSAGE_COLS, _evidence_source("message"), "m.role <> 'system'", params,
                "m", semantic=False,
            )  # fmt: skip
        return [MessageHit(**_message(r[:-1]), score=r[-1]) for r in rows]

    def search_turns_by_embedding(
        self,
        space_ids: list[str] | None,
        query_vec: list[float],
        domains: list[str] | None = None,
        top_k: int = 20,
    ) -> list[TurnHit]:
        if top_k <= 0:
            return []
        params = {
            **self._evidence_params(space_ids, domains),
            "k": top_k,
            "vector": _vector_text(query_vec),
        }
        with self._tx() as cur:
            rows = self._ranked_evidence(
                cur, _TURN_COLS, _evidence_source("turn"), "TRUE", params, "u", semantic=True
            )
        return [TurnHit(**_turn(r[:-1]), score=1 - r[-1]) for r in rows]

    def get_messages_by_ids(
        self,
        space_ids: list[str] | None,
        domains: list[str] | None,
        pairs: list[tuple[str, str]],
    ) -> list[EvidenceMessage]:
        if not pairs:
            return []
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""SELECT {_MESSAGE_COLS} {_EV_EPISODES}{_EV_MESSAGES}
                    JOIN unnest(%(episodes)s::text[], %(ids)s::text[]) WITH ORDINALITY
                        AS hit(eid, mid, n) ON hit.eid = e.id AND hit.mid = m.message_id
                    WHERE {_EV_SCOPE} AND m.role <> 'system'
                    ORDER BY hit.n"""
                ),
                {
                    **self._evidence_params(space_ids, domains),
                    "episodes": [p[0] for p in pairs],
                    "ids": [p[1] for p in pairs],
                },
            )
            return [EvidenceMessage(**_message(row)) for row in cur.fetchall()]

    def _find(
        self,
        kind: str,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None,
        domains: list[str] | None,
    ) -> list[tuple]:
        """Up to two matches, one per (space, conversation), by space id then conversation."""
        cols, joins, where = _FIND[kind]
        with self._tx() as cur:
            cur.execute(
                self._q(
                    f"""SELECT DISTINCT ON (e.space_id, e.conversation_key) {cols}
                    {_EV_EPISODES}{joins}
                    WHERE {_EV_SCOPE} AND {where}
                      AND (%(conversation)s::text IS NULL OR e.conversation_key = %(conversation)s)
                    ORDER BY e.space_id, e.conversation_key, e.id LIMIT 2"""
                ),
                {
                    **self._evidence_params(space_ids, domains),
                    "id": memory_id,
                    "conversation": conversation_key,
                },
            )
            return cur.fetchall()

    def find_episode(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
        domains: list[str] | None = None,
    ) -> list[Episode]:
        rows = self._find("episode", memory_id, space_ids, conversation_key, domains)
        return [_episode(row) for row in rows]

    def find_message(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
        domains: list[str] | None = None,
    ) -> list[EvidenceMessage]:
        rows = self._find("message", memory_id, space_ids, conversation_key, domains)
        return [EvidenceMessage(**_message(row)) for row in rows]

    def find_turn(
        self,
        memory_id: str,
        space_ids: list[str] | None,
        conversation_key: str | None = None,
        domains: list[str] | None = None,
    ) -> list[EvidenceTurn]:
        rows = self._find("turn", memory_id, space_ids, conversation_key, domains)
        return [EvidenceTurn(**_turn(row)) for row in rows]

    def list_conversation_messages(
        self,
        conversation_key: str,
        space_ids: list[str] | None,
        limit: int | None,
        domains: list[str] | None = None,
    ) -> list[ConversationMessage]:
        params = {
            **self._evidence_params(space_ids, domains),
            "conversation": conversation_key,
            "limit": limit,
        }
        with self._tx() as cur:
            # The three statements see one snapshot.
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            if space_ids:
                cur.execute(
                    self._q(f"SELECT s.id FROM {SCHEMA}.spaces s WHERE {_EV_SPACE}"), params
                )
                if {row[0] for row in cur.fetchall()} != set(space_ids):
                    raise SpaceNotFoundError(f"Space not found among {sorted(set(space_ids))}")
            cur.execute(
                self._q(
                    f"""SELECT DISTINCT s.project_id {_EV_EPISODES}{_EV_MESSAGES}
                    WHERE {_EV_SCOPE} AND e.conversation_key = %(conversation)s LIMIT 2"""
                ),
                params,
            )
            if len(cur.fetchall()) > 1:
                raise AmbiguousConversationError(
                    f"Conversation {conversation_key} is visible in more than one project"
                )
            cur.execute(
                self._q(
                    f"""SELECT * FROM (
                        SELECT {", ".join(f"m.{name}" for name in _CONVERSATION_FIELDS)}
                        FROM {SCHEMA}.messages m
                        WHERE m.conversation_key = %(conversation)s
                          AND m.role IN ('user', 'assistant', 'tool')
                          AND EXISTS (SELECT 1 {_EV_EPISODES} WHERE {_EV_SCOPE}
                              AND m.project_id = s.project_id
                              AND m.conversation_key = e.conversation_key
                              AND m.msg_seq BETWEEN e.message_seq_start AND e.message_seq_end)
                        ORDER BY m.msg_seq DESC LIMIT %(limit)s) page
                    ORDER BY msg_seq"""
                ),
                params,
            )
            return [
                ConversationMessage.model_validate(
                    dict(zip(_CONVERSATION_FIELDS, row, strict=True))
                )
                for row in cur.fetchall()
            ]
