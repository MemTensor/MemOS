"""Multi-channel retrieval for the decision status judge, scoped to one Space."""

from __future__ import annotations

import re

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_index import _vectors
from .add_layout import current_schema
from .decision_evidence import decision_text
from .entry_recall import _anchors, _query_text, _same_topic, _weighted_keys
from .index import reciprocal_rank


if TYPE_CHECKING:
    from collections.abc import Callable


logger = get_logger(__name__)
_DECISIONS = ("entry_type = 'decision'", ())


def status_guard(cur: Any, space: str, incoming: list[str]) -> dict:
    """Detect concurrent changes including new candidates without loading all bodies."""
    cur.execute(
        sql.DECISION_STATUS_GUARD,
        (incoming, space, incoming),
    )
    return dict(cur.fetchone())


def prepare_vectors(store: Any, space: str, rows: dict, embedder: Callable | None) -> None:
    """Embed only new text, outside transactions. Reuse the vectors at index time."""
    if embedder is None:
        return
    with store.transaction(readonly=True) as cur:
        cur.execute(
            sql.EXISTING_ENTRY_IDS,
            (space, list(rows)),
        )
        seen = {r["id"] for r in cur.fetchall()}
    fresh = [row for key, row in rows.items() if key not in seen]
    if not fresh:
        return
    try:
        vectors = _vectors(
            embedder, [decision_text(row) for row in fresh], store.dim, scope="embedding.decision"
        )
    except LeaseLostError:
        raise
    except Exception as exc:
        logger.warning("Decision recall embedding unavailable (%s)", type(exc).__name__)
        return
    for row, vector in zip(fresh, vectors, strict=True):
        row["embedding"] = vector


def _channels(
    cur: Any, schema: str, config: str, space: str, row: dict, limit: int
) -> dict[str, list[str]]:
    """Only return identifiers. A matching objection also votes for its active parent."""
    channels = {}
    terms = list(dict.fromkeys(re.findall(r"\w+", _query_text(row).casefold())))[:64]
    if terms:
        cur.execute(
            sql.DECISION_TEXT_ROOTS,
            (config, " OR ".join(terms), space, limit),
        )
        channels["fts"] = [r["root"] for r in cur.fetchall()]
    if vector := row.get("embedding"):
        cur.execute(
            sql.DECISION_VECTOR_ROOTS,
            (space, vector, limit),
        )
        channels["vector"] = [r["root"] for r in cur.fetchall()]
    channels["anchor"] = _anchors(
        cur, schema, space, _weighted_keys(row["extra"]["anchor_keys"]), limit, _DECISIONS
    )
    channels["topic"] = _same_topic(cur, schema, space, row["topic_ids"], limit, _DECISIONS)
    return channels


def _rankings(
    cur: Any, config: str, space: str, rows: dict, limit: int, guard: dict
) -> tuple[dict[str, dict[str, float]], dict[str, int]]:
    """Fuse channels within each fresh draft, preserving the candidate order per draft."""
    hits: dict[str, set[str]] = defaultdict(set)
    replay = set(guard["replay"] or [])
    rankings = {key: defaultdict(float) for key in rows if key not in replay}
    if guard["eligible"]:
        schema = current_schema(cur)
        for key, scores in rankings.items():
            for channel, ids in _channels(cur, schema, config, space, rows[key], limit * 2).items():
                hits[channel].update(ids)
                for rank, root in enumerate(dict.fromkeys(ids), 1):
                    scores[root] += reciprocal_rank(rank)
    return rankings, {name: len(ids) for name, ids in hits.items()}


def _families(cur: Any, space: str, roots: list[str]) -> dict[str, list[str]]:
    """Fetch IDs only. Keep each active root and all its open objections together."""
    if not roots:
        return {}
    cur.execute(
        sql.DECISION_FAMILIES,
        (space, roots, roots),
    )
    parents = []
    children = defaultdict(list)
    for item in cur.fetchall():
        if item["parent_decision_id"] is None:
            parents.append(item["id"])
        else:
            children[item["parent_decision_id"]].append(item["id"])
    return {root: [root, *children[root]] for root in parents}


def retrieve_candidates(
    cur: Any, config: str, space: str, rows: dict, limit: int, guard: dict
) -> tuple[list[str], dict, dict[str, list[str]]]:
    """Give each draft its own root budget, loading each selected body just once."""
    rankings, channels = _rankings(cur, config, space, rows, limit, guard)
    roots = list(dict.fromkeys(root for scores in rankings.values() for root in scores))
    families = _families(cur, space, roots)
    candidates = {
        key: sorted(scores.keys() & families.keys(), key=lambda i: (-scores[i], i))[:limit]
        for key, scores in rankings.items()
    }
    selected = list(
        dict.fromkeys(
            item for ids in candidates.values() for root in ids for item in families[root]
        )
    )
    stats = {
        "limit": limit,
        "eligible": guard["eligible"],
        "selected": len(selected),
        "channels": channels,
        "skipped_families": 0,
    }
    return selected, stats, candidates


def retrieve(
    cur: Any, config: str, space: str, rows: dict, limit: int, guard: dict
) -> tuple[list[str], dict]:
    """Fuse per-draft rankings. Charge every active and conflict row to the same budget."""
    rankings, channels = _rankings(cur, config, space, rows, limit, guard)
    scores: dict[str, float] = defaultdict(float)
    for ranking in rankings.values():
        for root, score in ranking.items():
            scores[root] += score
    families = _families(cur, space, list(scores))
    selected = []
    skipped = 0
    for root in sorted(families, key=lambda i: (-scores[i], i)):
        if len(selected) == limit:
            break
        if len(selected) + len(families[root]) > limit:
            skipped += 1
            continue
        selected.extend(families[root])
    stats = {
        "limit": limit,
        "eligible": guard["eligible"],
        "selected": len(selected),
        "channels": channels,
        "skipped_families": skipped,
    }
    return selected, stats
