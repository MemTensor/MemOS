"""Scoped reads from the same PostgreSQL rows that Add commits."""

from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from memos.project_dbs.exceptions import AmbiguousConversationError, SpaceNotFoundError
from memos.project_dbs.item import TimeRange, TopicFilter
from memos.project_memory.add_layout import entry_item, load_topics
from memos.project_memory.index import Vector
from memos.project_memory.topic_projection import topic_snapshot
from memos.project_memory.views import (
    ENTRY_FIELDS,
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


@dataclass(frozen=True)
class Scope:
    tenant: str | None
    spaces: tuple[str, ...] | None
    domains: tuple[str, ...] = ()

    def params(self) -> dict:
        return {
            "tenant": self.tenant,
            "spaces": None if self.spaces is None else list(self.spaces),
            "domains": list(self.domains),
        }


@dataclass
class Hit:
    group: str
    data: dict
    score: float
    current_session: bool = False
    kind: str | None = None

    @property
    def key(self) -> tuple:
        key = (self.group, self.data.get("space_id", ""), self.data["id"])
        if self.kind in {"turn", "message"}:
            return (*key, self.kind, self.data["conversation_id"])
        return key


SPACE = """(%(tenant)s::text IS NULL OR s.project_id=%(tenant)s)
       AND (%(spaces)s::text[] IS NULL OR s.id=ANY(%(spaces)s))"""
DOMAIN = "(cardinality(%(domains)s::text[])=0 OR d.domain=ANY(%(domains)s))"
TOPICS = "FROM topics t JOIN spaces s ON s.id=t.space_id JOIN domains d ON d.id=t.domain_id"
EPISODES = """FROM episodes e JOIN spaces s ON s.id=e.space_id
              LEFT JOIN topics t ON t.id=e.topic_id AND t.space_id=e.space_id LEFT JOIN domains d ON d.id=t.domain_id"""
LIVE = "(s.clear_time IS NULL OR e.create_time>s.clear_time)"
MESSAGES = """ JOIN messages m ON m.project_id=s.project_id AND m.conversation_key=e.conversation_key
               AND m.msg_seq BETWEEN e.message_seq_start AND e.message_seq_end"""
TRACE_SCOPE = f"{SPACE} AND {DOMAIN} AND {LIVE}"
EPISODE_COLS = "e.id, e.space_id, e.conversation_key AS conversation_id, e.topic_id"
MESSAGE_COLS = """m.message_id AS id, m.message_id, m.conversation_key AS conversation_id,
                  e.space_id, e.id AS episode_id, e.topic_id, m.content, m.role, m.role_id,
                  m.role_name, m.agent_id, m.tool_calls, m.tool_call_id, m.chat_time, m.task_id AS source_task_id"""
TURN_COLS = """u.turn_id AS id, u.turn_id, u.conversation_key AS conversation_id, u.msg_ids AS message_ids,
               e.space_id, e.id AS episode_id, e.topic_id, u.content"""
TS_QUERY = "replace(plainto_tsquery(%(config)s::regconfig,%(query)s)::text,' & ',' | ')::tsquery"


def _evidence_source(kind: str) -> str:
    """Choose one visible Episode per source before applying rank and LIMIT. A Turn
    needs its entire interval; a Message needs only its own sequence number."""
    if kind == "message":
        source = "FROM messages m"
        alias = "m"
        bounds = "m.msg_seq BETWEEN e.message_seq_start AND e.message_seq_end"
    else:
        source = """FROM turns u
                    JOIN messages first_msg ON (first_msg.project_id,first_msg.conversation_key,first_msg.message_id)=
                        (u.project_id,u.conversation_key,u.msg_ids[1])
                    JOIN messages last_msg ON (last_msg.project_id,last_msg.conversation_key,last_msg.message_id)=
                        (u.project_id,u.conversation_key,u.msg_ids[cardinality(u.msg_ids)])"""
        alias = "u"
        bounds = (
            "first_msg.msg_seq >= e.message_seq_start AND last_msg.msg_seq <= e.message_seq_end"
        )
    return f"""{source} JOIN LATERAL (
               SELECT e.id,e.topic_id,e.space_id {EPISODES}
               WHERE {TRACE_SCOPE} AND s.project_id={alias}.project_id
                 AND e.conversation_key={alias}.conversation_key AND {bounds}
               ORDER BY e.space_id,e.id LIMIT 1) e ON true"""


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
                   FROM ({statement}) scored) ranked WHERE position<=%(k)s"""
    cur.execute(
        statement
        + f" ORDER BY measure {order}"
        + (", (%(session)s=ANY(conversation_ids)) DESC NULLS LAST" if alias in {"t", "x"} else "")
        + ", id, space_id"
        + (", conversation_id" if alias in {"u", "m"} else "")
        + ("" if per_topic else " LIMIT %(k)s"),
        params,
    )
    return cur.fetchall()


def _search_rows(cur, fields, source, where, params, alias, *, lexical=True, per_topic=False):
    from psycopg2 import DataError, OperationalError

    text = (
        _ranked(cur, fields, source, where, params, alias, per_topic=per_topic) if lexical else []
    )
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
    rows = load_topics(cur, "t.id=ANY(%s)", (ids,), entry_ids=entry_ids) if ids else []
    return {row["id"]: topic_snapshot(row).model_dump(exclude_none=True) for row in rows}


def _entries(topic):
    return [*topic.decisions, *topic.experiences, *topic.timeline]


def _snapshot(topic, entries=None):
    """The topic_snapshot of a project_dbs Topic: the topic row as load_topics read it, the
    entries (default: the Topic's own) as Add dicts."""
    row = {
        "id": topic.id,
        "domain": topic.domain,
        "topic_name": topic.topic_name,
        "topic_summary": topic.topic_summary,
        "topic_description": topic.topic_description,
        "create_time": topic.create_time,
        "update_time": topic.update_time,
        "sources": [source.model_dump(mode="json", exclude_unset=True) for source in topic.sources],
        **{field: [] for field in ENTRY_FIELDS.values()},
    }
    for entry in _entries(topic) if entries is None else entries:
        row[ENTRY_FIELDS[entry.entry_type]].append(entry_item(entry))
    return topic_snapshot(row).model_dump(exclude_none=True)


def _in_scope(scope, space_id):
    return scope.spaces is None or space_id in scope.spaces


def _header(snapshot):
    return {k: v for k, v in snapshot.items() if k not in ENTRY_FIELDS.values()}


def _items(snapshot):
    return [(kind, item) for kind, field in ENTRY_FIELDS.items() for item in snapshot[field]]


def _topic_preview(snap, space, order):
    """`order`: entry id -> position in the storage preview (latest modified first)."""
    data = topic_detail(_header(snap), space, [], False)
    for kind, field in ENTRY_FIELDS.items():
        recent = sorted(snap[field], key=lambda item: order[item["id"]])
        data[field] = [
            {
                k: v
                for k, v in entry_view(kind, item, False).items()
                if k not in {"history", "conflicts"}
            }
            for item in recent
        ]
    return data


class RetrievalStore:
    def __init__(self, pool: Any, schema: str = "project_memory", db: Any = None):
        self.pool = pool
        self.schema = schema
        self.db = db  # BaseProjectDB: get, list and message reads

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
        if len(tenants) != 1 or set(scope.spaces) != {r["id"] for r in rows}:
            raise MissingSpaceError
        if any(
            set(scope.domains) - {r["domain"] for r in rows if r["id"] == space}
            for space in scope.spaces
        ):
            raise UnknownDomainError
        return Scope(tenants.pop(), scope.spaces, scope.domains)

    def recall(
        self,
        scope: Scope,
        channel: str,
        query: str,
        vector: Vector | None,
        session: str | None,
        limit: int,
        threshold: float = 0.45,
    ) -> tuple[list[Hit], bool]:
        params = {
            **scope.params(),
            "k": max(10, limit * 2),
            "query": query,
            "session": session,
            "config": self.schema + ".zh",
            "vector": vector.sql_value() if vector else None,
        }
        with self.cursor() as cur:
            if channel == "project":
                return self._topics(cur, params, session, threshold)
            if channel == "episode":
                return self._episodes(cur, params, session)
            if channel == "trajectory":
                return self._trajectory(cur, params, session)
            raise ValueError("Unknown project recall channel")

    def _topics(self, cur, params, session, threshold):
        cols = "t.id,t.space_id,t.conversation_ids,'topic' AS kind"
        text, vec, partial = _search_rows(cur, cols, TOPICS, f"{SPACE} AND {DOMAIN}", params, "t")
        roots = _rank_topics(text, vec, session)
        ids = [r["id"] for _, _, r in roots][: params["k"]]
        entries = defaultdict(list)
        if ids:
            cols = """COALESCE(x.parent_decision_id,x.id) AS id,t.space_id,t.id AS topic_id,
                      t.conversation_ids,x.entry_type AS kind"""
            text, vec, missing = _search_rows(
                cur,
                cols,
                TOPICS + " JOIN project_entries x ON x.topic_id=t.id",
                "t.id=ANY(%(ids)s) AND (x.status=0 OR x.parent_decision_id IS NOT NULL)",
                {**params, "ids": ids},
                "x",
                per_topic=True,
            )
            partial |= missing
            for score, rank, row in _rank_topics(text, vec, session):
                entries[row["topic_id"]].append((score, rank, row))
        entry_ids = [row["id"] for ranked in entries.values() for _, _, row in ranked]
        snapshots = _snapshots(cur, ids, entry_ids)
        hits = []
        for root_score, root_rank, root in roots[: len(ids)]:
            sid, tid = root["space_id"], root["id"]
            snap = snapshots[tid]
            header = _header(snap)
            current = bool(session and session in root["conversation_ids"])
            items = {item["id"]: (kind, item) for kind, item in _items(snap)}
            ranked = [
                (score, rank, *items[row["id"]])
                for score, rank, row in entries[tid]
                if row["id"] in items
            ]
            score = max([root_score, *(s for s, *_ in ranked)])
            if score >= threshold:
                data = topic_detail(header, sid, [(k, v) for _, _, k, v in ranked], False)
                hits.append(
                    Hit("project_item_list", {**data, "relativity": score}, root_rank, current)
                )
        hits.sort(key=lambda h: (-h.data["relativity"], -h.score, not h.current_session, h.key))
        return hits[: params["k"]], partial

    def _episodes(self, cur, params, session):
        cols = EPISODE_COLS + ", e.episode_summary AS content"
        text, vec, partial = _search_rows(
            cur, cols, EPISODES, TRACE_SCOPE + " AND e.episode_summary <> ''", params, "e"
        )
        hits = {}
        for lane in (text, vec):
            for rank, row in enumerate(lane, 1):
                key = row["id"]
                if key not in hits:
                    data = {k: v for k, v in row.items() if k != "measure"}
                    hits[key] = Hit(
                        "project_item_list", data, 0, row["conversation_id"] == session, "episode"
                    )
                hits[key].score += 1 / (60 + rank)
        return _ordered_hits(hits.values(), params["k"]), partial

    def _trajectory(self, cur, params, session):
        text = _ranked(
            cur,
            MESSAGE_COLS,
            _evidence_source("message"),
            "m.role<>'system'",
            params,
            "m",
        )
        _, turns, partial = _search_rows(
            cur, TURN_COLS, _evidence_source("turn"), "TRUE", params, "u", lexical=False
        )
        if not text:
            hits = [_trace_hit(row, "turn", 1 - row["measure"], session) for row in turns]
            return _ordered_hits(hits, params["k"]), partial

        # Give every member the rank of its best matching Turn, regardless of Turn length.
        # Message ids are local to a tenant and conversation. The Episode identifies its Space.
        scores = defaultdict(float)
        rows = {}
        for rank, row in enumerate(text, 1):
            key = row["conversation_id"], row["id"]
            scores[key] = 0.6 / (60 + rank)
            rows[key] = row
        best_turn = {}
        for rank, turn in enumerate(turns, 1):
            for mid in turn["message_ids"]:
                best_turn.setdefault(
                    (turn["conversation_id"], mid), (0.4 / (60 + rank), turn["episode_id"])
                )
        for key, (score, _episode_id) in best_turn.items():
            scores[key] += score
        keys = list(scores)
        missing = [key for key in keys if key not in rows]
        if missing:
            cur.execute(
                f"""SELECT {MESSAGE_COLS} {EPISODES}{MESSAGES}
                         JOIN unnest(%(episodes)s::text[],%(ids)s::text[]) AS hit(eid,mid)
                           ON hit.eid=e.id AND hit.mid=m.message_id
                         WHERE {TRACE_SCOPE} AND m.role<>'system'""",
                {
                    **params,
                    "episodes": [best_turn[k][1] for k in missing],
                    "ids": [k[1] for k in missing],
                },
            )
            rows.update({(r["conversation_id"], r["id"]): r for r in cur})
        return _ordered_hits(
            [_trace_hit(rows[k], "message", scores[k], session) for k in keys if k in rows],
            params["k"],
        ), partial

    def get(
        self,
        scope: Scope,
        memory_id: str,
        metadata_only: bool,
        kind: str | None = None,
        conversation: str | None = None,
    ) -> dict | None:
        # The gateway can return a typed reference; Add also accepts caller-assigned opaque IDs.
        if kind is None:
            for prefix, evidence in (
                ("msg_", "message"),
                ("turn_", "turn"),
                ("ep-", "episode"),
                ("episode_", "episode"),
            ):
                if memory_id.startswith(prefix):
                    kind = evidence
                    break
        if not (kind or conversation):
            found = self._get_memory(scope, memory_id, metadata_only)
            if found is not None:
                return found
        return self._get_evidence(scope, memory_id, metadata_only, kind, conversation)

    def _get_memory(self, scope, memory_id, metadata_only):
        """A topic (topic_ id) or an entry; a decision child-row id reads as its decision."""
        if memory_id.startswith("topic_"):
            topics = self.db.get_topics_detail([memory_id], with_entries=not metadata_only)
            if not topics or not _in_scope(scope, topics[0].space_id):
                return None
            topic = topics[0]
            data = {
                "topic_id": topic.id,
                "space_id": topic.space_id,
                "kind": "topic",
                "id": topic.id,
                "cache_policy": "live",
            }
            if metadata_only:
                return data
            snap = _snapshot(topic)
            return {**topic_detail(_header(snap), topic.space_id, _items(snap), True), **data}
        entry = self.db.get_entry(memory_id)
        if entry is None or not _in_scope(scope, entry.space_id):
            return None
        data = {
            "topic_id": entry.topic_id,
            "space_id": entry.space_id,
            "kind": entry.entry_type,
            "id": entry.id,
            "cache_policy": "live",
        }
        if metadata_only:
            return data
        (topic,) = self.db.get_topics_detail([entry.topic_id], with_entries=False)
        snap = _snapshot(topic, [entry])
        header = _header(snap)
        kind, item = next((k, i) for k, i in _items(snap) if i["id"] == entry.id)
        return {
            **entry_view(kind, item, True),
            "domain": header["domain"],
            "topic_name": header["topic_name"],
            **data,
        }

    def _get_evidence(self, scope, memory_id, metadata_only, kind, conversation):
        spaces = None if scope.spaces is None else list(scope.spaces)
        matches = []
        for evidence, find, row_of in (
            ("episode", self.db.find_episode, _episode_row),
            ("message", self.db.find_message, _message_row),
            ("turn", self.db.find_turn, _turn_row),
        ):
            if kind and evidence != kind:
                continue
            matches.extend(
                {**row_of(found), "kind": evidence, "cache_policy": "live"}
                for found in find(memory_id, spaces, conversation)
            )
        if len(matches) > 1:
            raise AmbiguousMemoryError
        if matches:
            row = matches[0]
            return {
                k: v
                for k, v in row.items()
                if not metadata_only
                or k in {"kind", "id", "space_id", "conversation_id", "cache_policy"}
            }
        return None

    def _assert_spaces(self, spaces):
        try:
            self.db.assert_spaces(list(spaces))
        except SpaceNotFoundError as exc:
            raise MissingSpaceError from exc

    def list_topics(self, scope: Scope, page: int, size: int | None, filters: dict) -> dict:
        if not scope.spaces:
            raise MissingSpaceError
        self._assert_spaces(scope.spaces)
        # related_id is ignored for now.
        _, bounds = parse_topic_filters({k: v for k, v in filters.items() if k != "related_id"})
        ranges = defaultdict(dict)
        for field, op, bound in bounds:
            ranges[field][op] = bound
        groups = (
            [TopicFilter(**{field: TimeRange(**ops) for field, ops in ranges.items()})]
            if ranges
            else None
        )
        (space,) = scope.spaces
        listed = self.db.list_topics(space, groups, page, size, preview_size=5)
        return {
            "space_id": space,
            "total": listed.total,
            "topic_detail_list": [
                _topic_preview(
                    _snapshot(topic),
                    space,
                    {entry.id: n for n, entry in enumerate(_entries(topic))},
                )
                for topic in listed.items
            ],
        }

    def list_entries(
        self, scope: Scope, topic: str, kind: str, page: int, size: int
    ) -> dict | None:
        topics = self.db.get_topics_detail([topic], with_entries=False)
        if not topics or not _in_scope(scope, topics[0].space_id):
            return None
        listed = self.db.list_entries(topic, kind, page=page, size=size)
        items = []
        if listed.items:
            snap = _snapshot(topics[0], listed.items)
            by_id = {item["id"]: entry_view(kind, item, True) for item in snap[ENTRY_FIELDS[kind]]}
            items = [by_id[entry.id] for entry in listed.items]
        return {"total": listed.total, "entry_detail_list": items}

    def messages(self, scope: Scope, conversation: str, limit: int | None) -> list[dict]:
        """Read each message once, even when multiple authorized Episodes cover it."""
        if scope.spaces:
            self._assert_spaces(scope.spaces)
        spaces = None if scope.spaces is None else list(scope.spaces)
        try:
            rows = self.db.list_conversation_messages(conversation, spaces, limit)
        except AmbiguousConversationError as exc:
            raise AmbiguousMemoryError from exc
        return [
            {k: v for k, v in row.model_dump(exclude={"msg_seq"}).items() if v is not None}
            for row in rows
        ]


def _episode_row(episode):
    return {
        "id": episode.id,
        "space_id": episode.space_id,
        "conversation_id": episode.conversation_key,
        "topic_id": episode.topic_id,
        "content": episode.episode_summary,
    }


def _message_row(message):
    m = message.model_dump()
    return {
        "id": m["message_id"],
        "message_id": m["message_id"],
        "conversation_id": m["conversation_key"],
        **{
            k: m[k]
            for k in (
                "space_id",
                "episode_id",
                "topic_id",
                "content",
                "role",
                "role_id",
                "role_name",
                "agent_id",
                "tool_calls",
                "tool_call_id",
                "chat_time",
            )
        },
        "source_task_id": m["task_id"],
    }


def _turn_row(found):
    return {
        "id": found.turn.turn_id,
        "turn_id": found.turn.turn_id,
        "conversation_id": found.turn.conversation_key,
        "message_ids": found.turn.msg_ids,
        "space_id": found.space_id,
        "episode_id": found.episode_id,
        "topic_id": found.topic_id,
        "content": found.turn.content,
    }


def _trace_hit(row, kind, score, session):
    fields = (
        "id",
        "space_id",
        "conversation_id",
        "content",
        "message_id",
        "message_ids",
        "role",
        "tool_calls",
    )
    data = {k: row[k] for k in fields if row.get(k) is not None}
    return Hit("project_item_list", data, score, data["conversation_id"] == session, kind)


def _ordered_hits(hits, k):
    ordered = sorted(hits, key=lambda h: (-h.score, not h.current_session, h.key))[:k]
    if ordered:
        for hit in ordered:
            hit.data["relativity"] = hit.score / ordered[0].score
    return ordered
