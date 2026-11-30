"""Scoped reads from the same PostgreSQL rows that Add commits."""

from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from memos.project_dbs.postgres_rows import _ENTRY_COLS, entries_from_rows
from memos.project_dbs.postgres_writer import tuple_cursor
from memos.project_memory import evidence_reads
from memos.project_memory.add_layout import current_schema, entry_item
from memos.project_memory.index import Vector
from memos.project_memory.topic_projection import topic_snapshot
from memos.project_memory.views import (
    ENTRY_FIELDS,
    PROJECT_ITEM_TYPES,
    budget,
    entry_view,
    parse_topic_filters,
    topic_detail,
)


class MissingSpaceError(LookupError):
    pass


class AmbiguousMemoryError(LookupError):
    pass


class UnknownDomainError(ValueError):
    pass


class EvidenceUnavailableError(LookupError):
    pass


@dataclass(frozen=True)
class Scope:
    tenant: str | None
    spaces: tuple[str, ...] | None
    domains: tuple[str, ...] = ()
    domain_ids: frozenset[str] | None = None

    def params(self) -> dict:
        return {
            "tenant": self.tenant,
            "spaces": None if self.spaces is None else list(self.spaces),
            "domains": list(self.domains),
            "domain_ids": sorted(self.domain_ids) if self.domain_ids is not None else None,
        }


@dataclass
class Hit:
    group: str
    data: dict
    score: float
    current_session: bool = False
    bucket: dict | None = None

    @property
    def key(self) -> tuple:
        scope = self.bucket["cube_id"] if self.bucket is not None else self.data.get("space_id", "")
        return self.group, scope, self.data["id"]


SPACE = """(%(tenant)s::text IS NULL OR s.project_id=%(tenant)s)
       AND (%(spaces)s::text[] IS NULL OR s.id=ANY(%(spaces)s))"""
DOMAIN = """(cardinality(%(domains)s::text[])=0 OR d.domain=ANY(%(domains)s))
    AND (%(domain_ids)s::text[] IS NULL OR d.id=ANY(%(domain_ids)s))"""
TOPICS = """FROM topics t JOIN spaces s ON s.id=t.space_id
    JOIN domains d ON (d.space_id,d.id)=(t.space_id,t.domain_id)"""
TS_QUERY = "replace(plainto_tsquery(%(config)s::regconfig,%(query)s)::text,' & ',' | ')::tsquery"


def _ranked(cur, fields, source, where, params, alias, *, semantic=False, per_topic=False):
    if semantic:
        # Keep the distance expression indexable by pgvector.
        measure = f"{alias}.embedding <=> %(vector)s::vector"
        condition = f"{alias}.embedding IS NOT NULL"
        order = "ASC"
    else:
        measure = f"ts_rank_cd({alias}.search_tsv, q)"
        source += f" CROSS JOIN (SELECT {TS_QUERY} AS q) query_terms"
        condition = f"{alias}.search_tsv @@ q"
        order = "DESC"
    statement = f"SELECT {fields}, {measure} AS measure {source} WHERE {where} AND {condition}"
    if per_topic:
        statement = f"""SELECT DISTINCT ON (topic_id,id) * FROM ({statement}) matches
                        ORDER BY topic_id,id,measure {order}"""
        statement = f"""SELECT * FROM (SELECT scored.*, row_number() OVER
                   (PARTITION BY topic_id ORDER BY measure {order}, id) AS position
                   FROM ({statement}) scored) ranked WHERE position<=6"""
    cur.execute(
        statement
        + f" ORDER BY measure {order}"
        + ", (%(session)s=ANY(conversation_ids)) DESC NULLS LAST, id, space_id"
        + (" LIMIT %(entry_candidates)s" if per_topic else " LIMIT %(k)s"),
        params,
    )
    return cur.fetchall()


def _search_rows(cur, fields, source, where, params, alias, *, per_topic=False):
    from psycopg2 import DataError, OperationalError

    text = _ranked(cur, fields, source, where, params, alias, per_topic=per_topic)
    if params["vector"] is None:
        return text, [], True
    cur.execute("SAVEPOINT semantic_search")
    try:
        cur.execute(f"SET LOCAL statement_timeout = '{round(budget(75))}ms'")
        semantic = _ranked(
            cur, fields, source, where, params, alias, semantic=True, per_topic=per_topic
        )
    except (DataError, OperationalError):
        cur.execute("ROLLBACK TO SAVEPOINT semantic_search")
        return text, [], True
    finally:
        cur.execute("RELEASE SAVEPOINT semantic_search")
        cur.execute(f"SET LOCAL statement_timeout = '{round(budget(240))}ms'")
    return text, [r for r in semantic if 1 - r["measure"] >= 0.35], False


def _rank_topics(lexical, semantic, session):
    """The strongest matching row determines relevance; use reciprocal ranks to break ties."""
    scores = {}
    for rows, is_vector in ((lexical, False), (semantic, True)):
        seen = set()
        for rank, row in enumerate(rows, 1):
            key = row["id"]
            score = 1 - row["measure"] if is_vector else row["measure"] / (row["measure"] + 0.1)
            current = bool(session and session in row["conversation_ids"])
            if current and row["kind"] == "topic":
                score = min(1, score + 0.1)
            strength, rrf, _ = scores.get(key, (0, 0, row))
            scores[key] = max(strength, score), rrf + (0 if key in seen else 1 / (60 + rank)), row
            seen.add(key)
    return sorted(scores.values(), key=lambda item: (-item[0], -item[1], item[2]["id"]))


def _snapshots(cur, ids, entry_ids=None):
    if not ids:
        return {}
    cur.execute(
        f"""SELECT t.id,d.domain,t.topic_name,t.topic_summary,t.topic_description,t.sources,
                   t.first_chat_time AS create_time,t.last_chat_time AS update_time
            {TOPICS} WHERE t.id=ANY(%s)""",
        (ids,),
    )
    topics = {row["id"]: {**row, **{field: [] for field in ENTRY_FIELDS.values()}} for row in cur}
    if topics and entry_ids != []:
        schema = current_schema(cur)
        with tuple_cursor(cur) as entries:
            entries.execute(
                f"""SELECT {_ENTRY_COLS} FROM project_entries e
                    WHERE e.topic_id=ANY(%s) AND e.status=0
                      AND (%s::text[] IS NULL OR e.id=ANY(%s::text[]))
                    ORDER BY e.chat_time,e.id""",
                (list(topics), entry_ids, entry_ids),
            )
            for entry in entries_from_rows(entries, entries.fetchall(), True, schema):
                item = entry_item(entry)
                if entry.entry_type == "experience":
                    item.update(content=entry.content, version=entry.version)
                topics[entry.topic_id][ENTRY_FIELDS[entry.entry_type]].append(item)
    return {key: topic_snapshot(row).model_dump(exclude_none=True) for key, row in topics.items()}


def _header(snapshot):
    return {k: v for k, v in snapshot.items() if k not in ENTRY_FIELDS.values()}


def _items(snapshot):
    return [(kind, item) for kind, field in ENTRY_FIELDS.items() for item in snapshot[field]]


def _component(header, item):
    return {
        **item,
        "topic_id": header["id"],
        "space_id": header["space_id"],
        "domain": header["domain"],
        "topic_name": header["topic_name"],
    }


def _topic_component(header):
    return _component(
        header,
        {
            "id": header["id"],
            "content": header["topic_summary"],
            "time": header["update_time"],
            "topic_description": header["topic_description"],
            "user_ids": sorted(
                {user for source in header.get("sources", []) for user in source["user_id"]}
            ),
        },
    )


def _topic_preview(snap, space, order):
    data = topic_detail(_header(snap), space, [], True)
    for kind, field in ENTRY_FIELDS.items():
        recent = sorted(snap[field], key=lambda item: order[item["id"]])
        data[field] = [
            {
                k: v
                for k, v in entry_view(kind, item, True).items()
                if k not in {"history", "conflicts"}
            }
            for item in recent
        ]
    return data


class RetrievalStore:
    def __init__(self, db: Any):
        # The upstream SQL still runs here on the project_db pool and schema.
        self.db = db
        self.pool = db.pool
        self.schema = db.schema

    @contextmanager
    def cursor(self) -> Iterator[Any]:
        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor

        conn = self.pool.getconn()
        try:
            with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
                cur.execute(
                    sql.SQL("SET LOCAL search_path TO {}, public").format(
                        sql.Identifier(self.schema)
                    )
                )
                cur.execute(f"SET LOCAL statement_timeout = '{round(budget(240))}ms'")
                yield cur
        finally:
            self.pool.putconn(conn)

    def validate(self, scope: Scope) -> Scope:
        if not scope.spaces:
            raise MissingSpaceError
        with self.cursor() as cur:
            cur.execute(
                f"""SELECT s.project_id,s.id,d.domain FROM spaces s
                         LEFT JOIN domains d ON d.space_id=s.id WHERE {SPACE}""",
                scope.params(),
            )
            rows = cur.fetchall()
        tenants = {r["project_id"] for r in rows}
        if set(scope.spaces) != {r["id"] for r in rows}:
            raise MissingSpaceError
        if any(
            set(scope.domains) - {r["domain"] for r in rows if r["id"] == space}
            for space in scope.spaces
        ):
            raise UnknownDomainError
        project_id = next(iter(tenants)) if len(tenants) == 1 else None
        return Scope(project_id, scope.spaces, scope.domains, scope.domain_ids)

    def recall(
        self,
        scope: Scope,
        query: str,
        vector: Vector | None,
        session: str | None,
        limit: int,
        threshold: float = 0.45,
        result_format: str = "topic",
        item_types: frozenset[str] = PROJECT_ITEM_TYPES,
    ) -> tuple[list[Hit], bool]:
        params = {
            **scope.params(),
            "k": max(10, limit * 2),
            "entry_candidates": max(60, limit * 12),
            "query": query,
            "session": session,
            "config": self.schema + ".zh",
            "vector": vector.sql_value() if vector else None,
        }
        with self.cursor() as cur:
            return self._topics(cur, params, session, threshold, result_format, item_types)

    def _topics(self, cur, params, session, threshold, result_format, item_types):
        where = f"{SPACE} AND {DOMAIN}"
        cols = "t.id,t.space_id,t.conversation_ids,'topic' AS kind"
        text, vec, partial = _search_rows(cur, cols, TOPICS, where, params, "t")
        roots = {r["id"]: (score, rank, r) for score, rank, r in _rank_topics(text, vec, session)}
        entries = defaultdict(list)
        if entry_types := item_types - {"topic"}:
            cols = """COALESCE(x.parent_decision_id,x.id) AS id,t.space_id,t.id AS topic_id,
                      t.conversation_ids,x.entry_type AS kind"""
            text, vec, missing = _search_rows(
                cur,
                cols,
                TOPICS + " JOIN project_entries x ON x.topic_id=t.id",
                f"{where} AND x.entry_type=ANY(%(entry_types)s) "
                "AND (x.status=0 OR x.parent_decision_id IS NOT NULL)",
                {**params, "entry_types": sorted(entry_types)},
                "x",
                per_topic=True,
            )
            partial |= missing
            for score, rank, row in _rank_topics(text, vec, session):
                entries[row["topic_id"]].append((score, rank, row))
        candidates = set(entries) | (roots.keys() if "topic" in item_types else set())

        def priority(tid):
            root = roots.get(tid, (0, 0, None)) if "topic" in item_types else (0, 0, None)
            score, rank, _ = max([root, *entries[tid]], key=lambda hit: hit[:2])
            return -score, -rank, tid

        ids = [tid for tid in sorted(candidates, key=priority) if -priority(tid)[0] >= threshold][
            : params["k"]
        ]
        entry_ids = [
            r["id"] for tid in ids for score, _, r in entries[tid][:6] if score >= threshold
        ]
        snapshots = _snapshots(cur, ids, entry_ids)
        hits = []
        for tid in ids:
            snap = snapshots[tid]
            root_score, root_rank, root = roots.get(tid, (0, 0, None))
            sid = (root or entries[tid][0][2])["space_id"]
            header = {**_header(snap), "space_id": sid}
            current = bool(root and session and session in root["conversation_ids"])
            items = {item["id"]: (kind, item) for kind, item in _items(snap)}
            ranked = [
                (score, rank, *items[r["id"]])
                for score, rank, r in entries[tid]
                if r["id"] in items
            ]
            if result_format == "topic":
                score, rank, _ = priority(tid)
                data = topic_detail(
                    header, sid, [(kind, item) for _, _, kind, item in ranked], False
                )
                hits.append(
                    Hit("topic_detail_list", {**data, "relativity": -score}, -rank, current)
                )
                continue
            if "topic" in item_types and root is not None and root_score >= threshold:
                hits.append(
                    Hit(
                        "project_item_list",
                        {
                            **_topic_component(header),
                            "relativity": root_score,
                        },
                        root_rank,
                        current,
                    )
                )
            for score, rank, kind, item in ranked:
                data = _component(header, entry_view(kind, item, False))
                hits.append(Hit("project_item_list", {**data, "relativity": score}, rank, current))
        hits.sort(key=lambda h: (-h.data["relativity"], -h.score, not h.current_session, h.key))
        return hits[: params["k"]], partial

    def search_windows(self, scope: Scope, vector: Vector, limit: int) -> list[dict] | None:
        with self.cursor() as cur:
            return evidence_reads.search_windows(cur, scope.params(), vector, limit)

    def read_message(
        self,
        scope: Scope,
        conversation_key: str,
        message_id: str,
        source_path: str,
        start: int = 0,
        limit: int = 1024,
    ) -> dict | None:
        if not scope.tenant:
            raise ValueError("Reading original messages requires an authorized project")
        if start < 0 or limit < 1:
            raise ValueError("start must be nonnegative and limit must be positive")
        with self.cursor() as cur:
            if not evidence_reads.installed(cur):
                raise EvidenceUnavailableError
            return evidence_reads.read_message(
                cur, scope.params(), conversation_key, message_id, source_path, start, limit
            )

    def grep_messages(
        self,
        scope: Scope,
        pattern: str,
        role: str | None = None,
        tool_name: str | None = None,
        ignore_case: bool = False,
        conversation_id: str | None = None,
        cursor: tuple[str, int, str, int] | None = None,
    ) -> dict:
        if not scope.tenant:
            raise ValueError("Searching original messages requires an authorized project")
        if not pattern:
            raise ValueError("pattern must be a nonempty literal string")
        with self.cursor() as cur:
            if not evidence_reads.installed(cur):
                raise EvidenceUnavailableError
            return evidence_reads.grep_messages(
                cur,
                scope.params(),
                pattern=pattern,
                role=role,
                tool_name=tool_name,
                ignore_case=ignore_case,
                conversation=conversation_id,
                after=cursor,
                limit=20,
            )

    def get(
        self, scope: Scope, memory_id: str, kind: str | None = None, conversation: str | None = None
    ) -> dict | None:
        params = {**scope.params(), "id": memory_id}
        with self.cursor() as cur:
            if kind == "window":
                matches = evidence_reads.read_window(cur, params, memory_id, conversation)
                if len(matches) > 1:
                    raise AmbiguousMemoryError
                return {**matches[0], "id": memory_id, "kind": "window"} if matches else None
            cur.execute(
                f"""SELECT t.id AS topic_id,t.space_id,'topic' AS kind,t.id {TOPICS}
                    WHERE {SPACE} AND {DOMAIN} AND t.id=%(id)s
                    UNION ALL SELECT t.id,t.space_id,x.entry_type,COALESCE(x.parent_decision_id,x.id)
                    {TOPICS} JOIN project_entries x ON x.topic_id=t.id
                    WHERE {SPACE} AND {DOMAIN} AND x.id=%(id)s
                      AND (x.status=0 OR x.parent_decision_id IS NOT NULL)""",
                params,
            )
            row = cur.fetchone()
            if not row:
                return None
            snap = _snapshots(cur, [row["topic_id"]])[row["topic_id"]]
            header = {**_header(snap), "space_id": row["space_id"]}
            if row["kind"] == "topic":
                return {
                    **topic_detail(header, row["space_id"], _items(snap), True),
                    "kind": "topic",
                }
            result = next(((k, i) for k, i in _items(snap) if i["id"] == row["id"]), None)
            if result is None:
                return None
            kind, item = result
            return {**_component(header, entry_view(kind, item, True)), "kind": kind}

    def list_topics(self, scope: Scope, page: int, size: int | None, filters: dict) -> dict:
        scope = self.validate(scope)
        params = scope.params()
        where = f"{SPACE} AND {DOMAIN}"
        related, bounds = parse_topic_filters(filters)
        if related is not None:
            params["related"] = related
            where += """ AND EXISTS(SELECT 1 FROM jsonb_array_elements(t.sources) src
                WHERE (src->'user_id') ? %(related)s OR src->>'agent_id'=%(related)s
                   OR (src->'agent_id') ? %(related)s)"""
        operators = {"gte": ">=", "gt": ">", "lte": "<=", "lt": "<", "eq": "="}
        chat_times = {"create_time": "first_chat_time", "update_time": "last_chat_time"}
        for field, op, bound in bounds:
            name = f"{field}_{op}"
            params[name] = bound
            where += f" AND t.{chat_times[field]} {operators[op]} %({name})s"
        with self.cursor() as cur:
            cur.execute(f"SELECT count(*) AS n {TOPICS} WHERE {where}", params)
            total = cur.fetchone()["n"]
            sql = f"SELECT t.id {TOPICS} WHERE {where} ORDER BY t.update_time DESC,t.id"
            if size is not None:
                sql += " LIMIT %(size)s OFFSET %(offset)s"
                params.update(size=size, offset=(page - 1) * size)
            cur.execute(sql, params)
            ids = [r["id"] for r in cur]
            cur.execute(
                """SELECT id FROM (
                SELECT id, row_number() OVER (PARTITION BY topic_id,entry_type ORDER BY chat_time DESC,id) n
                FROM project_entries WHERE topic_id=ANY(%s) AND status=0
            ) preview WHERE n<=5 ORDER BY n,id""",
                (ids,),
            )
            entry_ids = [row["id"] for row in cur]
            order = {entry_id: position for position, entry_id in enumerate(entry_ids)}
            snaps = _snapshots(cur, ids, entry_ids)
            (space,) = scope.spaces
            return {
                "space_id": space,
                "total": total,
                "topic_detail_list": [_topic_preview(snaps[i], space, order) for i in ids],
            }

    def list_entries(
        self, scope: Scope, topic: str, kind: str, page: int, size: int
    ) -> dict | None:
        params = {
            **scope.params(),
            "topic": topic,
            "kind": kind,
            "size": size,
            "offset": (page - 1) * size,
        }
        with self.cursor() as cur:
            cur.execute(
                f"SELECT t.id {TOPICS} WHERE {SPACE} AND {DOMAIN} AND t.id=%(topic)s", params
            )
            if cur.fetchone() is None:
                return None
            where = (
                "FROM project_entries WHERE topic_id=%(topic)s AND entry_type=%(kind)s AND status=0"
            )
            cur.execute("SELECT count(*) AS n " + where, params)
            total = cur.fetchone()["n"]
            cur.execute(
                "SELECT id "
                + where
                + " ORDER BY chat_time DESC,id LIMIT %(size)s OFFSET %(offset)s",
                params,
            )
            ids = [row["id"] for row in cur]
            items = []
            if ids:
                snap = _snapshots(cur, [topic], ids)[topic]
                by_id = {
                    item["id"]: entry_view(kind, item, True) for item in snap[ENTRY_FIELDS[kind]]
                }
                items = [by_id[i] for i in ids]
            return {"total": total, "entry_detail_list": items}

    def messages(
        self, scope: Scope, conversation: str, limit: int | None, dedup: bool = False
    ) -> list[dict]:
        with self.cursor() as cur:
            if scope.spaces:
                cur.execute(f"SELECT s.id FROM spaces s WHERE {SPACE}", scope.params())
                if {row["id"] for row in cur} != set(scope.spaces):
                    raise MissingSpaceError
            params = {**scope.params(), "conversation": conversation, "limit": limit}
            if not evidence_reads.installed(cur):
                raise EvidenceUnavailableError
            visible = evidence_reads.VISIBLE_MESSAGES
            cur.execute(f"SELECT DISTINCT m.project_id {visible} LIMIT 2", params)
            if len(cur.fetchall()) > 1:
                raise AmbiguousMemoryError
            fields = f"""m.message_id,m.role,m.content,m.chat_time,m.role_id,m.role_name,
                m.tool_calls,m.message_seq AS seq,
                CASE WHEN m.role='tool' THEN COALESCE(
                    (SELECT c->'function' FROM jsonb_array_elements(m.tool_calls) c
                       WHERE c->>'id'=m.tool_call_id LIMIT 1),
                    (SELECT c->'function' FROM messages input
                       CROSS JOIN LATERAL jsonb_array_elements(input.tool_calls) c
                       WHERE (input.project_id,input.conversation_key)=(m.project_id,m.conversation_key)
                         AND input.role='assistant' AND input.message_seq<m.message_seq
                         AND c->>'id'=m.tool_call_id
                         AND EXISTS (SELECT 1 FROM ({evidence_reads.GRANTS}) g
                             WHERE (g.project_id,g.conversation_key)=(input.project_id,input.conversation_key)
                               AND input.message_seq BETWEEN g.first_seq AND g.last_seq)
                       ORDER BY input.message_seq DESC LIMIT 1)
                ) END AS tool"""
            query = f"SELECT {fields} {visible}"
            if dedup:
                keys = """role,chat_time,content,CASE WHEN tool IS NOT NULL
                    THEN jsonb_build_array(tool->'arguments')
                    ELSE jsonb_path_query_array(coalesce(tool_calls,'[]'), '$[*].function.arguments')
                    END"""
                query = f"SELECT DISTINCT ON ({keys}) * FROM ({query}) raw ORDER BY {keys},seq DESC"
            cur.execute(
                f"SELECT * FROM (SELECT * FROM ({query}) visible ORDER BY seq DESC LIMIT %(limit)s) recent ORDER BY seq",
                params,
            )
            messages = []
            for row in cur:
                data = {
                    key: value
                    for key, value in row.items()
                    if key not in {"seq", "tool_calls", "tool"}
                }
                data.update(
                    role_id=row["role_id"] or "", role_name=row["role_name"] or row["role_id"] or ""
                )
                if call := row["tool"]:
                    data.update(tool_name=call["name"], tool_args=call["arguments"])
                messages.append(data)
            return messages
