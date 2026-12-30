"""S4 retrieves related entries for each draft across all Topics in a Space.

Timeline events are append-only and skip retrieval. Fuse four rankings with RRF (k=60).
1. Full-text matches for the draft content and quote.
2. Vector similarity to the draft content when S4 has an embedder.
3. Shared keys between extra.anchor_keys and draft citations. Keys starting with anchor:
   score three points and other keys score one. Ignore keys occurring more than
   max(3, n/3) times because they do not distinguish entries in this batch.
4. Membership in a Topic assigned to the current Episode.

Retrieve only ACTIVE parents. Load archived decisions and conflicts with their parent.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any, Literal

from memos.project_dbs import sql
from memos.project_memory import config
from memos.project_memory.add_evidence import anchor_keys as anchor_keys_of
from memos.project_memory.index import fuse_rankings


if TYPE_CHECKING:
    from collections.abc import Iterable


DEFAULT_LIMIT = config.S4_ENTRY_RECALL_LIMIT
_ANCHOR_WEIGHT = {"anchor:": float(config.VERIFIED_ANCHOR_WEIGHT)}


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
        sql.recall_text(schema, scope[0]),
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
        sql.recall_vector(schema, scope[0]),
        (space_id, *scope[1], sql.vector_text(query_vector), limit),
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
    cur.execute(sql.recall_anchors(schema, scope[0]), (space_id, *scope[1], list(keys)))
    rows = cur.fetchall()
    counts: dict[str, int] = defaultdict(int)
    for row in rows:
        for key in row["keys"] or []:
            counts[key] += 1
    common = max(config.ANCHOR_FREQUENCY_FLOOR, len(rows) // config.ANCHOR_FREQUENCY_DIVISOR)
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
        sql.recall_same_topic(schema, scope[0]), (space_id, *scope[1], list(topic_ids), limit)
    )
    return [row["id"] for row in cur.fetchall()]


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
    picked = [key for key, _ in fuse_rankings(channels.values(), limit=limit)]
    if not picked:
        return []
    cur.execute(sql.recalled_topics(schema), (picked,))
    found = {row["id"]: row for row in cur.fetchall()}
    return [
        {"id": entry_id, "topic_ids": list(found[entry_id]["topic_ids"])}
        for entry_id in picked
        if entry_id in found
    ]
