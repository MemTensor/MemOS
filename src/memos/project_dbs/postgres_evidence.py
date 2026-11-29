"""Retrieval reads of Add's rows (episodes, messages, turns) for the PostgreSQL backend.

The SQL reproduces memos.project_memory.store (RetrievalStore) so retrieval can switch to
BaseProjectDB with identical rows, order and scores: a message or Turn is evidence only
through an Episode of the scope; the scope is the spaces (None: any), the domain of the
Episode's topic (None or []: any) and Episodes created after the space clear_time.
Queries name the default schema project_memory; callers move them with qualify.
Every function runs on a plain tuple cursor and takes named (pyformat) parameters.
"""

import json

from typing import Any

from memos.project_dbs.exceptions import AmbiguousConversationError, SpaceNotFoundError
from memos.project_dbs.item import (
    ConversationMessage,
    Episode,
    EpisodeHit,
    EvidenceMessage,
    EvidenceTurn,
    MessageHit,
    Turn,
    TurnHit,
)
from memos.project_dbs.postgres_rows import SCHEMA, qualify


SPACE = "(%(spaces)s::text[] IS NULL OR s.id = ANY(%(spaces)s))"
DOMAIN = "(cardinality(%(domains)s::text[]) = 0 OR d.domain = ANY(%(domains)s))"
EPISODES = f"""FROM {SCHEMA}.episodes e JOIN {SCHEMA}.spaces s ON s.id = e.space_id
    LEFT JOIN {SCHEMA}.topics t ON t.id = e.topic_id AND t.space_id = e.space_id
    LEFT JOIN {SCHEMA}.domains d ON d.id = t.domain_id"""
LIVE = "(s.clear_time IS NULL OR e.create_time > s.clear_time)"
SCOPE = f"{SPACE} AND {DOMAIN} AND {LIVE}"
MESSAGES = f""" JOIN {SCHEMA}.messages m ON m.project_id = s.project_id
    AND m.conversation_key = e.conversation_key
    AND m.msg_seq BETWEEN e.message_seq_start AND e.message_seq_end"""
_TURN_ENDS = f"""JOIN {SCHEMA}.messages first_msg
        ON (first_msg.project_id, first_msg.conversation_key, first_msg.message_id) =
           (u.project_id, u.conversation_key, u.msg_ids[1])
    JOIN {SCHEMA}.messages last_msg
        ON (last_msg.project_id, last_msg.conversation_key, last_msg.message_id) =
           (u.project_id, u.conversation_key, u.msg_ids[cardinality(u.msg_ids)])"""
# Both ends of the ordered Turn must be inside the Episode.
TURNS = f""" JOIN {SCHEMA}.turns u ON u.project_id = s.project_id
    AND u.conversation_key = e.conversation_key
    {_TURN_ENDS}
    AND first_msg.msg_seq >= e.message_seq_start AND last_msg.msg_seq <= e.message_seq_end"""
# Any query term matches: plainto_tsquery ANDs the terms, so turn & into |.
TS_QUERY = "replace(plainto_tsquery(%(config)s::regconfig, %(query)s)::text, ' & ', ' | ')::tsquery"

_EPISODE_FIELDS = ("id", "space_id", "conversation_key", "message_seq_start", "message_seq_end",
                   "previous_episode_id", "topic_id", "episode_summary", "first_chat_time",
                   "last_chat_time", "create_time")  # fmt: skip
EPISODE_COLS = ", ".join(f"e.{name}" for name in _EPISODE_FIELDS)
# `id` and `conversation_id` keep the store's output names: its ORDER BY uses them.
MESSAGE_COLS = """m.message_id AS id, m.conversation_key AS conversation_id, e.space_id,
    e.id AS episode_id, e.topic_id, m.content, m.role, m.role_id, m.role_name, m.agent_id,
    m.tool_calls, m.tool_call_id, m.chat_time, m.task_id"""
_MESSAGE_FIELDS = ("message_id", "conversation_key", "space_id", "episode_id", "topic_id",
                   "content", "role", "role_id", "role_name", "agent_id", "tool_calls",
                   "tool_call_id", "chat_time", "task_id")  # fmt: skip
TURN_COLS = """u.turn_id AS id, u.conversation_key AS conversation_id, u.project_id,
    u.msg_ids, u.content, e.space_id, e.id AS episode_id, e.topic_id"""


def scope_params(space_ids: list[str] | None, domains: list[str] | None, schema: str) -> dict:
    return {
        "spaces": None if space_ids is None else list(space_ids),
        "domains": list(domains or []),
        "config": f"{schema}.zh",
    }


def vector_literal(query_vec: list[float]) -> str:
    """The query vector as text, the way the store sends it."""
    return json.dumps([float(x) for x in query_vec], allow_nan=False)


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


def _evidence_source(kind: str) -> str:
    """One visible Episode per message / Turn (lowest space id, then Episode id), chosen
    before rank and LIMIT. A Turn needs its whole interval, a message its own msg_seq."""
    if kind == "message":
        source, alias = f"FROM {SCHEMA}.messages m", "m"
        bounds = "m.msg_seq BETWEEN e.message_seq_start AND e.message_seq_end"
    else:
        source, alias = f"FROM {SCHEMA}.turns u {_TURN_ENDS}", "u"
        bounds = (
            "first_msg.msg_seq >= e.message_seq_start AND last_msg.msg_seq <= e.message_seq_end"
        )
    return f"""{source} JOIN LATERAL (
        SELECT e.id, e.topic_id, e.space_id {EPISODES}
        WHERE {SCOPE} AND s.project_id = {alias}.project_id
          AND e.conversation_key = {alias}.conversation_key AND {bounds}
        ORDER BY e.space_id, e.id LIMIT 1) e ON true"""


def _ranked(
    cur: Any,
    schema: str,
    fields: str,
    source: str,
    where: str,
    params: dict,
    alias: str,
    *,
    semantic: bool,
) -> list[tuple]:
    """Rows plus their raw measure (ts_rank_cd; cosine distance for vectors) last, best
    first, then id, space id (and conversation for messages and Turns), at most k."""
    if semantic:  # the distance itself keeps the ordering indexable
        measure = f"{alias}.embedding <=> %(vector)s::vector"
        condition = f"{alias}.embedding IS NOT NULL"
        order = "ASC"
    else:
        measure = f"ts_rank_cd({alias}.search_tsv, q)"
        source += f" CROSS JOIN (SELECT {TS_QUERY} AS q) query_terms"
        condition = f"{alias}.search_tsv @@ q"
        order = "DESC"
    tie = ", conversation_id" if alias in {"u", "m"} else ""
    cur.execute(
        qualify(
            f"""SELECT {fields}, {measure} AS measure {source} WHERE {where} AND {condition}
                ORDER BY measure {order}, id, space_id{tie} LIMIT %(k)s""",
            schema,
        ),
        params,
    )
    return cur.fetchall()


def _score(measure: float, semantic: bool) -> float:
    return 1 - measure if semantic else measure


def search_episodes(
    cur: Any, schema: str, scope: dict, query: str | list[float], top_k: int, semantic: bool
) -> list[EpisodeHit]:
    params = {**scope, "k": top_k}
    if semantic:
        params["vector"] = vector_literal(query)
    else:
        params["query"] = query
    rows = _ranked(
        cur,
        schema,
        EPISODE_COLS,
        EPISODES,
        f"{SCOPE} AND e.episode_summary <> ''",
        params,
        "e",
        semantic=semantic,
    )
    return [EpisodeHit(episode=_episode(r[:-1]), score=_score(r[-1], semantic)) for r in rows]


def search_messages(cur: Any, schema: str, scope: dict, query: str, top_k: int) -> list[MessageHit]:
    params = {**scope, "k": top_k, "query": query}
    rows = _ranked(
        cur,
        schema,
        MESSAGE_COLS,
        _evidence_source("message"),
        "m.role <> 'system'",
        params,
        "m",
        semantic=False,
    )
    return [MessageHit(**_message(r[:-1]), score=r[-1]) for r in rows]


def search_turns(
    cur: Any, schema: str, scope: dict, query_vec: list[float], top_k: int
) -> list[TurnHit]:
    params = {**scope, "k": top_k, "vector": vector_literal(query_vec)}
    rows = _ranked(
        cur, schema, TURN_COLS, _evidence_source("turn"), "TRUE", params, "u", semantic=True
    )
    return [TurnHit(**_turn(r[:-1]), score=1 - r[-1]) for r in rows]


def messages_by_ids(
    cur: Any, schema: str, scope: dict, pairs: list[tuple[str, str]]
) -> list[EvidenceMessage]:
    """Each (episode_id, message_id) whose Episode is in the scope and covers a non-system
    message of that id, in the order of `pairs`."""
    cur.execute(
        qualify(
            f"""SELECT {MESSAGE_COLS} {EPISODES}{MESSAGES}
                JOIN unnest(%(episodes)s::text[], %(ids)s::text[]) WITH ORDINALITY
                    AS hit(eid, mid, n) ON hit.eid = e.id AND hit.mid = m.message_id
                WHERE {SCOPE} AND m.role <> 'system'
                ORDER BY hit.n""",
            schema,
        ),
        {**scope, "episodes": [p[0] for p in pairs], "ids": [p[1] for p in pairs]},
    )
    return [EvidenceMessage(**_message(row)) for row in cur.fetchall()]


_FIND = {
    "episode": (EPISODE_COLS, "", "e.id = %(id)s AND e.episode_summary <> ''"),
    "message": (MESSAGE_COLS, MESSAGES, "m.message_id = %(id)s AND m.role <> 'system'"),
    "turn": (TURN_COLS, TURNS, "u.turn_id = %(id)s"),
}


def find(
    cur: Any, schema: str, scope: dict, kind: str, memory_id: str, conversation_key: str | None
) -> list:
    """Up to two matches, one per (space, conversation), by space id then conversation."""
    cols, joins, where = _FIND[kind]
    cur.execute(
        qualify(
            f"""SELECT DISTINCT ON (e.space_id, e.conversation_key) {cols} {EPISODES}{joins}
                WHERE {SCOPE} AND {where}
                  AND (%(conversation)s::text IS NULL OR e.conversation_key = %(conversation)s)
                ORDER BY e.space_id, e.conversation_key, e.id LIMIT 2""",
            schema,
        ),
        {**scope, "id": memory_id, "conversation": conversation_key},
    )
    rows = cur.fetchall()
    if kind == "episode":
        return [_episode(row) for row in rows]
    if kind == "message":
        return [EvidenceMessage(**_message(row)) for row in rows]
    return [EvidenceTurn(**_turn(row)) for row in rows]


_CONVERSATION_FIELDS = ("message_id", "role", "content", "chat_time", "role_id", "role_name",
                        "tool_calls", "tool_call_id", "msg_seq")  # fmt: skip


def conversation_messages(
    cur: Any,
    schema: str,
    scope: dict,
    space_ids: list[str] | None,
    conversation_key: str,
    limit: int | None,
) -> list[ConversationMessage]:
    """Run under REPEATABLE READ by the caller, so the three statements see one snapshot."""
    if space_ids:
        cur.execute(qualify(f"SELECT s.id FROM {SCHEMA}.spaces s WHERE {SPACE}", schema), scope)
        if {row[0] for row in cur.fetchall()} != set(space_ids):
            raise SpaceNotFoundError(f"Space not found among {sorted(set(space_ids))}")
    params = {**scope, "conversation": conversation_key, "limit": limit}
    cur.execute(
        qualify(
            f"""SELECT DISTINCT s.project_id {EPISODES}{MESSAGES}
                WHERE {SCOPE} AND e.conversation_key = %(conversation)s LIMIT 2""",
            schema,
        ),
        params,
    )
    if len(cur.fetchall()) > 1:
        raise AmbiguousConversationError(
            f"Conversation {conversation_key} is visible in more than one project"
        )
    cur.execute(
        qualify(
            f"""SELECT * FROM (
                    SELECT {", ".join(f"m.{name}" for name in _CONVERSATION_FIELDS)}
                    FROM {SCHEMA}.messages m
                    WHERE m.conversation_key = %(conversation)s
                      AND m.role IN ('user', 'assistant', 'tool')
                      AND EXISTS (SELECT 1 {EPISODES} WHERE {SCOPE}
                          AND m.project_id = s.project_id
                          AND m.conversation_key = e.conversation_key
                          AND m.msg_seq BETWEEN e.message_seq_start AND e.message_seq_end)
                    ORDER BY m.msg_seq DESC LIMIT %(limit)s) page
                ORDER BY msg_seq""",
            schema,
        ),
        params,
    )
    return [
        ConversationMessage.model_validate(dict(zip(_CONVERSATION_FIELDS, row, strict=True)))
        for row in cur.fetchall()
    ]
