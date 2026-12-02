"""The retrieval SQL that RetrievalStore ran before the search moved to project_dbs, frozen
as the oracle of the equivalence tests (tests/project_dbs). Remove with the final cleanup."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any


@contextmanager
def legacy_cursor(pool: Any, schema: str = "project_memory") -> Iterator[Any]:
    """The transaction RetrievalStore.cursor() opened: a dictionary cursor on `schema`."""
    from psycopg2 import sql
    from psycopg2.extras import RealDictCursor

    conn = pool.getconn()
    try:
        with conn, conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            cur.execute(
                sql.SQL("SET LOCAL search_path TO {}, public").format(sql.Identifier(schema))
            )
            yield cur
    finally:
        pool.putconn(conn)


SPACE = """(%(tenant)s::text IS NULL OR s.project_id=%(tenant)s)
       AND (%(spaces)s::text[] IS NULL OR s.id=ANY(%(spaces)s))"""
DOMAIN = "(cardinality(%(domains)s::text[])=0 OR d.domain=ANY(%(domains)s))"
TOPICS = "FROM topics t JOIN spaces s ON s.id=t.space_id JOIN domains d ON d.id=t.domain_id"
EPISODES = """FROM episodes e JOIN spaces s ON s.id=e.space_id
              LEFT JOIN topics t ON t.id=e.topic_id AND t.space_id=e.space_id LEFT JOIN domains d ON d.id=t.domain_id"""
LIVE = "(s.clear_time IS NULL OR e.create_time>s.clear_time)"
MESSAGES = """ JOIN messages m ON m.project_id=s.project_id AND m.conversation_key=e.conversation_key
               AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end"""
TRACE_SCOPE = f"{SPACE} AND {DOMAIN} AND {LIVE}"
EPISODE_COLS = "e.id, e.space_id, e.conversation_key AS conversation_id, e.topic_id"
MESSAGE_COLS = """m.message_id AS id, m.message_id, m.conversation_key AS conversation_id,
                  e.space_id, e.id AS episode_id, e.topic_id, m.content, m.role, m.role_id,
                  m.role_name, m.agent_id, m.tool_calls, m.tool_call_id, m.chat_time, m.task_id AS source_task_id"""
TURN_COLS = """u.turn_id AS id, u.turn_id, u.conversation_key AS conversation_id, u.message_ids,
               e.space_id, e.id AS episode_id, e.topic_id, u.content"""
TS_QUERY = "replace(plainto_tsquery(%(config)s::regconfig,%(query)s)::text,' & ',' | ')::tsquery"


def _evidence_source(kind: str) -> str:
    """Choose one visible Episode per source before applying rank and LIMIT. A Turn
    needs its entire interval; a Message needs only its own sequence number."""
    if kind == "message":
        source = "FROM messages m"
        alias = "m"
        bounds = "m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end"
    else:
        source = """FROM turns u
                    JOIN messages first_msg ON (first_msg.project_id,first_msg.conversation_key,first_msg.message_id)=
                        (u.project_id,u.conversation_key,u.message_ids[1])
                    JOIN messages last_msg ON (last_msg.project_id,last_msg.conversation_key,last_msg.message_id)=
                        (u.project_id,u.conversation_key,u.message_ids[cardinality(u.message_ids)])"""
        alias = "u"
        bounds = (
            "first_msg.message_seq >= e.message_seq_start "
            "AND last_msg.message_seq <= e.message_seq_end"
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
