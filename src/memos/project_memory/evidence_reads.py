"""Read published evidence through the Add store's current space and domain grants."""

import re

from collections.abc import Iterator
from typing import Any

from memos.project_memory.add_evidence import source_ref, text_at
from memos.project_memory.index import Vector


GRANTS = """
    SELECT a.project_id, a.conversation_key, s.id AS space_id, d.id AS domain_id,
           r.first_seq, r.last_seq, a.index_progress->'window_keys' AS window_keys
    FROM add_jobs a
    CROSS JOIN LATERAL jsonb_to_recordset(a.scope_ranges)
      AS r(space_id text, domain_id text, first_seq bigint, last_seq bigint)
    JOIN spaces s ON s.id=r.space_id AND s.project_id=a.project_id
    JOIN domains d ON d.id=r.domain_id AND d.space_id=s.id
    WHERE a.job_kind='accept'
      AND (%(tenant)s::text IS NULL OR s.project_id=%(tenant)s)
      AND (%(spaces)s::text[] IS NULL OR s.id=ANY(%(spaces)s))
      AND (cardinality(%(domains)s::text[])=0 OR d.domain=ANY(%(domains)s))
      AND (%(domain_ids)s::text[] IS NULL OR d.id=ANY(%(domain_ids)s))
      AND (s.clear_time IS NULL OR a.accept_time>s.clear_time)
"""


# The source publisher provides the schema and grants used by evidence readers.
def installed(cur: Any) -> bool:
    cur.execute("""SELECT 1 FROM pg_attribute WHERE attrelid=to_regclass('add_jobs')
                   AND attname='scope_ranges' AND NOT attisdropped
                   AND EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid=to_regclass('messages')
                     AND attname='message_seq' AND NOT attisdropped)""")
    return cur.fetchone() is not None


WINDOWS = f"""
    FROM add_jobs w
    JOIN LATERAL (
      SELECT g.space_id FROM ({GRANTS}) g
      WHERE g.project_id=w.project_id AND g.conversation_key=w.conversation_key
        AND g.window_keys ? w.window_key
        AND NOT EXISTS (
          SELECT 1 FROM jsonb_array_elements(w.window_data->'source_refs') ref
          LEFT JOIN messages m ON (m.project_id,m.conversation_key,m.message_id)=
               (w.project_id,w.conversation_key,ref->>'message_id') AND m.role<>'system'
          WHERE NOT (
            ref->>'source_path' ~ '^/(content|tool_calls/[0-9]{{1,8}}/function/arguments)$'
            AND (ref->>'start')::bigint >= 0
            AND (ref->>'end')::bigint > (ref->>'start')::bigint
            AND (ref->>'end')::bigint <= char_length(
              to_jsonb(m) #>> string_to_array(substr(ref->>'source_path',2), '/'))
            AND EXISTS (
              SELECT 1 FROM ({GRANTS}) source_grant
              WHERE source_grant.project_id=g.project_id
                AND source_grant.conversation_key=g.conversation_key
                AND (source_grant.space_id,source_grant.domain_id)=(g.space_id,g.domain_id)
                AND m.message_seq BETWEEN source_grant.first_seq AND source_grant.last_seq
            )
          ) IS TRUE
        )
      ORDER BY g.space_id,g.domain_id LIMIT 1
    ) visible ON true
    WHERE w.job_kind='window' AND jsonb_array_length(w.window_data->'source_refs')>0
"""

WINDOW_FIELDS = """w.window_key,w.conversation_key,w.window_data->>'content' AS content,
    (SELECT jsonb_agg(jsonb_build_object(
         'message_id',ref->'message_id','source_path',ref->'source_path',
         'start',ref->'start','end',ref->'end') ORDER BY position)
     FROM jsonb_array_elements(w.window_data->'source_refs') WITH ORDINALITY AS refs(ref,position))
    AS source_refs"""


def search_windows(cur: Any, params: dict, vector: Vector, limit: int) -> list[dict] | None:
    if not installed(cur):
        return None
    cur.execute(
        f"""SELECT {WINDOW_FIELDS}, 1-(w.embedding <=> %(vector)s::vector) AS score {WINDOWS}
            AND w.embedding IS NOT NULL AND w.window_data->>'model_id'=%(model)s
            ORDER BY w.embedding <=> %(vector)s::vector, w.conversation_key,w.window_key LIMIT %(limit)s""",
        {**params, "vector": vector.sql_value(), "model": vector.model, "limit": limit},
    )
    return [dict(row) for row in cur]


def search_messages(
    cur: Any, params: dict, vector: Vector, limit: int, threshold: float
) -> list[dict]:
    if not installed(cur):
        return []
    cur.execute(
        f"""WITH ranked_windows AS (
            SELECT w.project_id, w.conversation_key, w.window_key,
                   w.window_data->'source_refs' AS refs,
                   1-(w.embedding <=> %(vector)s::vector) AS relativity
            {WINDOWS}
            AND w.embedding IS NOT NULL AND w.window_data->>'model_id'=%(model)s
            ORDER BY w.embedding <=> %(vector)s::vector, w.conversation_key, w.window_key
            LIMIT %(limit)s
        ), fragments AS (
            SELECT w.project_id, w.conversation_key, w.window_key, r.ref->>'message_id' AS message_id,
                   w.relativity, r.position, substring(
                       to_jsonb(m) #>> string_to_array(substr(r.ref->>'source_path', 2), '/'),
                       (r.ref->>'start')::int + 1,
                       (r.ref->>'end')::int - (r.ref->>'start')::int
                   ) AS content
            FROM ranked_windows w
            CROSS JOIN LATERAL jsonb_array_elements(w.refs) WITH ORDINALITY AS r(ref, position)
            JOIN messages m ON (m.project_id,m.conversation_key,m.message_id)=
                               (w.project_id,w.conversation_key,r.ref->>'message_id')
            WHERE w.relativity >= %(threshold)s
        ), per_message AS (
            SELECT DISTINCT ON (project_id, conversation_key, message_id)
                   conversation_key AS conversation_id, message_id, content,
                   least(1, greatest(0, relativity)) AS relativity
            FROM fragments
            ORDER BY project_id, conversation_key, message_id, fragments.relativity DESC, window_key, position
        )
        SELECT conversation_id, message_id, content, relativity FROM per_message
        ORDER BY relativity DESC, conversation_id, message_id LIMIT %(limit)s""",
        {
            **params,
            "vector": vector.sql_value(),
            "model": vector.model,
            "limit": limit,
            "threshold": threshold,
        },
    )
    return [dict(row) for row in cur]


def read_window(cur: Any, params: dict, key: str, conversation: str | None) -> list[dict]:
    if not installed(cur):
        return []
    cur.execute(
        f"""SELECT {WINDOW_FIELDS} {WINDOWS} AND w.window_key=%(key)s
            AND (%(conversation)s::text IS NULL OR w.conversation_key=%(conversation)s) LIMIT 2""",
        {**params, "key": key, "conversation": conversation},
    )
    return [dict(row) for row in cur]


VISIBLE_MESSAGES = f"""
    FROM messages m WHERE m.role<>'system'
      AND (%(conversation)s::text IS NULL OR m.conversation_key=%(conversation)s)
      AND EXISTS (SELECT 1 FROM ({GRANTS}) g WHERE g.project_id=m.project_id
         AND g.conversation_key=m.conversation_key AND m.message_seq BETWEEN g.first_seq AND g.last_seq)
"""

PATH = re.compile(r"/(?:content|tool_calls/[0-9]{1,8}/function/arguments)", re.ASCII)


def read_message(
    cur, params: dict, conversation: str, message_id: str, path: str, start: int, limit: int
) -> dict | None:
    if not PATH.fullmatch(path):
        return None
    cur.execute(
        f"""SELECT m.message_id,m.content,m.tool_calls {VISIBLE_MESSAGES}
            AND m.message_id=%(message_id)s""",
        {**params, "conversation": conversation, "message_id": message_id},
    )
    row = cur.fetchone()
    text = text_at(row, path) if row else None
    if text is None or start > len(text):
        return None
    end = min(start + limit, len(text))
    return {
        "conversation_key": conversation,
        "source_ref": source_ref(message_id, path, start, end),
        "content": text[start:end],
        "next_start": end if end < len(text) else None,
    }


def _field_spans(
    text: str, chunks: list[dict] | None, literal: re.Pattern, length: int
) -> Iterator[tuple[int, int]]:
    if not chunks:
        yield from ((m.start(), m.start() + length) for m in literal.finditer(text))
        return
    # Use the complete field to check chunk offsets, and search around each
    # boundary as well because the query can be longer than the chunk overlap.
    spans = set()
    covered = 0
    for chunk in chunks:
        start, end = chunk["start_offset"], chunk["end_offset"]
        if not 0 <= start <= covered < end <= len(text) or chunk["content"] != text[start:end]:
            break
        for m in literal.finditer(chunk["content"]):
            spans.add((start + m.start(), start + m.start() + length))
        if start:
            first = max(0, start - length + 1)
            for m in literal.finditer(text[first : min(len(text), start + length - 1)]):
                spans.add((first + m.start(), first + m.start() + length))
        covered = end
    if covered < len(text):
        yield from ((m.start(), m.start() + length) for m in literal.finditer(text))
    else:
        yield from sorted(spans)


def grep_messages(
    cur: Any,
    params: dict,
    *,
    pattern: str,
    role: str | None,
    tool_name: str | None,
    ignore_case: bool,
    conversation: str | None,
    after: tuple | None,
    limit: int,
) -> dict:
    # POSIX literal mode also finds matches crossing chunk boundaries, and works
    # before the corresponding chunk_map fields have been published.
    cur.execute(
        f"""SELECT m.conversation_key,m.message_seq,m.message_id,m.turn_id,m.content,m.tool_calls,m.chunk_map
            {VISIBLE_MESSAGES}
            AND (%(role)s::text IS NULL OR m.role=%(role)s)
            AND (%(after_conversation)s::text IS NULL OR (m.conversation_key COLLATE "C",m.message_seq)
               >= (%(after_conversation)s,%(after_seq)s))
            AND (%(tool)s::text IS NULL OR EXISTS (
                SELECT 1 FROM jsonb_array_elements(m.tool_calls) c WHERE c->'function'->>'name'=%(tool)s
            ) OR EXISTS (
                SELECT 1 FROM messages input CROSS JOIN LATERAL jsonb_array_elements(input.tool_calls) c
                WHERE (input.project_id,input.conversation_key)=(m.project_id,m.conversation_key)
                  AND input.role='assistant' AND c->>'id'=m.tool_call_id
                  AND c->'function'->>'name'=%(tool)s
                  AND EXISTS (SELECT 1 FROM ({GRANTS}) g
                    WHERE (g.project_id,g.conversation_key)=(input.project_id,input.conversation_key)
                    AND input.message_seq BETWEEN g.first_seq AND g.last_seq)
            ))
            AND (m.content ~ %(regex)s OR EXISTS (SELECT 1 FROM jsonb_array_elements(m.tool_calls) c
                WHERE c->'function'->>'arguments' ~ %(regex)s))
            ORDER BY m.conversation_key COLLATE "C",m.message_seq""",
        {
            **params,
            "conversation": conversation,
            "role": role,
            "tool": tool_name,
            "after_conversation": after[0] if after else None,
            "after_seq": after[1] if after else None,
            "regex": ("(?iq)" if ignore_case else "(?q)") + pattern,
        },
    )
    literal = re.compile(f"(?={re.escape(pattern)})", re.IGNORECASE if ignore_case else 0)
    matches = []
    cursor = None
    for row in cur:
        fields = [
            "/content",
            *(f"/tool_calls/{i}/function/arguments" for i, _ in enumerate(row["tool_calls"] or [])),
        ]
        for path in sorted(fields):
            text = text_at(row, path) or ""
            chunks = (row["chunk_map"] or {}).get(path)
            for start, end in _field_spans(text, chunks, literal, len(pattern)):
                position = (row["conversation_key"], row["message_seq"], path, start)
                if after is not None and position <= after:
                    continue
                if len(matches) == limit:
                    return {"matches": matches, "next_cursor": cursor}
                matches.append(
                    {
                        "conversation_key": row["conversation_key"],
                        "turn_id": row["turn_id"],
                        "source_ref": source_ref(row["message_id"], path, start, end),
                        "content": text[max(0, start - 80) : end + 80],
                    }
                )
                cursor = position
    return {"matches": matches, "next_cursor": None}
