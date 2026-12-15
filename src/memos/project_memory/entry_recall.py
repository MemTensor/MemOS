"""S4 条目侧召回：在一个 Space 的所有 Topic 上为每条草稿找回可能相关的条目。

timeline 不召回（它只有追加）。四路召回用 RRF（k=60）融合：
1. FTS：草稿的 content 与 quote；
2. 向量：草稿 content 的向量（S4 有 embedder 时；没有就跳过这一路）；
3. anchor：条目 `extra.anchor_keys` 与草稿引用的 anchor key 的交集。anchor: 开头的 key 记 3 分，
   其余 1 分；出现次数超过 max(3, n/3) 的 key 先剔除，它在这批条目里没有区分度；
4. 同 Topic：条目已经挂在本 Episode 归入的 Topic 下。

只召回 ACTIVE 的父行条目；决策的旧结论和冲突项跟着父行（父行在召回里，子行由读取补齐）。
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any, Literal

from memos.project_memory.add_evidence import anchor_keys as anchor_keys_of


if TYPE_CHECKING:
    from collections.abc import Iterable


RRF_K = 60
DEFAULT_LIMIT = 12
_ANCHOR_WEIGHT = {"anchor:": 3.0}
_IDLE = 1.0  # a channel's weight for entries it ranks


def _query_text(draft: dict) -> str:
    return " ".join(part for part in (draft.get("content"), draft.get("quote")) if part)


def _draft_anchor_keys(draft: dict, episode: dict | None) -> list[str]:
    """The keys this draft's Episode observed, restricted to the anchors the draft cites."""
    if not episode:
        return []
    observed = {anchor.get("observation_id"): anchor for anchor in episode.get("anchors") or []}
    cited = [key for key in draft.get("anchor_ids") or [] if key in observed]
    keys = set(episode.get("anchor_keys") or anchor_keys_of(episode.get("anchors") or []))
    if cited:
        cited_keys = set(anchor_keys_of([observed[key] for key in cited]))
        keys = cited_keys or keys
    return sorted(keys)


def _weighted_keys(keys: Iterable[str]) -> dict[str, float]:
    return {
        key: next((w for p, w in _ANCHOR_WEIGHT.items() if key.startswith(p)), 1.0) for key in keys
    }


def _scope_filter(
    group: Literal["assigned", "other"] | None, topics: list[str]
) -> tuple[str, tuple]:
    """A shared predicate for every channel, before ranking, anchor counts and LIMIT."""
    if group == "assigned":
        return "entry_type = 'experience' AND topic_ids && %s::text[]", (topics,)
    if group == "other":
        return (
            "entry_type = 'experience' AND cardinality(topic_ids) > 0 "
            "AND NOT (topic_ids && %s::text[])",
            (topics,),
        )
    return "entry_type <> 'timeline'", ()


def _fts(
    cur: Any, schema: str, space_id: str, text: str, limit: int, scope: tuple[str, tuple]
) -> list[str]:
    cur.execute(
        f"""SELECT id FROM {schema}.project_entries
            WHERE space_id = %s AND status = 0 AND parent_decision_id IS NULL
              AND {scope[0]} AND search_tsv @@ plainto_tsquery(%s, %s)
            ORDER BY ts_rank_cd(search_tsv, plainto_tsquery(%s, %s)) DESC, chat_time DESC
            LIMIT %s""",
        (space_id, *scope[1], f"{schema}.zh", text, f"{schema}.zh", text, limit),
    )
    return [row["id"] for row in cur.fetchall()]


def _vector(
    cur: Any,
    schema: str,
    space_id: str,
    query_vector: list[float],
    limit: int,
    scope: tuple[str, tuple],
) -> list[str]:
    cur.execute(
        f"""SELECT id FROM {schema}.project_entries
            WHERE space_id = %s AND status = 0 AND parent_decision_id IS NULL
              AND {scope[0]} AND embedding IS NOT NULL
            ORDER BY embedding <=> %s::vector LIMIT %s""",
        (space_id, *scope[1], _vector_text(query_vector), limit),
    )
    return [row["id"] for row in cur.fetchall()]


def _anchors(
    cur: Any,
    schema: str,
    space_id: str,
    keys: dict[str, float],
    limit: int,
    scope: tuple[str, tuple],
) -> list[str]:
    if not keys:
        return []
    cur.execute(
        f"""SELECT id, COALESCE(extra->'anchor_keys', '[]'::jsonb) AS keys
            FROM {schema}.project_entries
            WHERE space_id = %s AND status = 0 AND parent_decision_id IS NULL
              AND {scope[0]}
              AND COALESCE(extra->'anchor_keys', '[]'::jsonb) ?| %s::text[]""",
        (space_id, *scope[1], list(keys)),
    )
    rows = cur.fetchall()
    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        for key in row["keys"] or []:
            counts[key] += 1
    common = max(3, len(rows) // 3)
    scored = []
    for row in rows:
        # The SQL overlap filter returns all of the entry's keys, including unrelated ones.
        score = sum(keys[key] for key in row["keys"] or [] if key in keys and counts[key] <= common)
        if score:
            scored.append((score, row["id"]))
    scored.sort(key=lambda pair: (-pair[0], pair[1]))
    return [entry_id for _, entry_id in scored[:limit]]


def _same_topic(
    cur: Any, schema: str, space_id: str, topic_ids: list[str], limit: int, scope: tuple[str, tuple]
) -> list[str]:
    if not topic_ids:
        return []
    cur.execute(
        f"""SELECT id FROM {schema}.project_entries
            WHERE space_id = %s AND status = 0 AND parent_decision_id IS NULL
              AND {scope[0]} AND topic_ids && %s
            ORDER BY chat_time DESC, id COLLATE "C" LIMIT %s""",
        (space_id, *scope[1], list(topic_ids), limit),
    )
    return [row["id"] for row in cur.fetchall()]


def _vector_text(query_vec: list[float]) -> str:
    import json

    return json.dumps([float(x) for x in query_vec], allow_nan=False)


def recall_entries(
    cur: Any,
    *,
    schema: str,
    space_id: str,
    draft: dict,
    topic_ids: list[str],
    episode: dict | None = None,
    limit: int = DEFAULT_LIMIT,
    experience_scope: Literal["assigned", "other"] | None = None,
    query_vector: list[float] | None = None,
) -> list[dict[str, Any]]:
    """The entries of the Space that may be the same rule or the same lesson, best first.

    Returns `{"id", "topic_ids"}` rows: the caller reads them through `load_topics` so the
    recalled entries carry exactly the shape the plan's own snapshots have.
    """
    text = _query_text(draft)
    if not text.strip():
        return []
    scope = _scope_filter(experience_scope, topic_ids)
    channels = {
        "fts": _fts(cur, schema, space_id, text, limit, scope),
        "anchor": _anchors(
            cur, schema, space_id, _weighted_keys(_draft_anchor_keys(draft, episode)), limit, scope
        ),
    }
    if experience_scope != "other":
        channels["topic"] = _same_topic(cur, schema, space_id, topic_ids, limit, scope)
    if query_vector is not None:
        channels["vector"] = _vector(cur, schema, space_id, query_vector, limit, scope)
    scores: dict[str, float] = defaultdict(float)
    for ids in channels.values():
        for rank, entry_id in enumerate(ids, start=1):
            scores[entry_id] += _IDLE / (RRF_K + rank)
    picked = sorted(scores, key=lambda entry_id: (-scores[entry_id], entry_id))[:limit]
    if not picked:
        return []
    cur.execute(
        f"""SELECT id, topic_ids FROM {schema}.project_entries
            WHERE id = ANY(%s::text[])""",
        (picked,),
    )
    found = {row["id"]: row for row in cur.fetchall()}
    return [
        {"id": entry_id, "topic_ids": list(found[entry_id]["topic_ids"])}
        for entry_id in picked
        if entry_id in found
    ]
