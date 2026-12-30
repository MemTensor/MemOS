"""Scoped Topic recall and optional vector projection preparation."""

from __future__ import annotations

import math
import re

from collections import OrderedDict
from copy import deepcopy
from threading import Lock
from time import monotonic
from typing import TYPE_CHECKING

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.postgres_writer import experience_content
from memos.project_memory import config

from .add_entry_fields import experience_retired
from .add_layout import child_key, experience_card, vector_values
from .decision_evidence import decision_text
from .entry_budget import remaining
from .entry_checkpoint import digest
from .index import fuse_rankings
from .judge import ModelError, ModelRequestError, log_model_issue, request_failure_category


if TYPE_CHECKING:
    from collections.abc import Callable

    from .add_store import PostgresAddStore


logger = get_logger(__name__)


# Bump this when the text sent to the summary embedder changes.
SUMMARY_PROJECTION_VERSION = 1


def summary_key(summary: str | None, model_id: str | None, dimension: int) -> str | None:
    if not summary or not model_id or not model_id.strip():
        return None
    return digest([SUMMARY_PROJECTION_VERSION, summary, model_id, dimension])


def _vector_literal(vector: list[float], dimension: int) -> str:
    values = list(map(float, vector))
    if len(values) != dimension or not all(map(math.isfinite, values)) or not any(values):
        raise ValueError("Invalid embedding vector")
    return "[" + ",".join(map(str, values)) + "]"


class _InvalidEmbeddingError(ValueError):
    """A provider response failed validation. Keep ValueError for input batch isolation."""


def _vectors(embedder: Callable, texts: list[str], dimension: int, *, scope: str) -> list[str]:
    try:
        vectors = embedder(texts)
    except LeaseLostError:
        raise
    except Exception as exc:
        log_model_issue(
            scope, request_failure_category(exc), action="propagate", error=exc, count=len(texts)
        )
        raise
    try:
        if len(vectors) != len(texts):
            raise ValueError("Embedding provider returned the wrong batch size")
        return [_vector_literal(vector, dimension) for vector in vectors]
    except (TypeError, ValueError, OverflowError) as exc:
        log_model_issue(scope, "validation", action="propagate", error=exc, count=len(texts))
        raise _InvalidEmbeddingError("Invalid embedding batch") from None


def _stored_summary(
    store: PostgresAddStore, episode: dict, summary: str, model_id: str | None
) -> str | None:
    key = summary_key(summary, model_id, store.dim)
    if not key or not episode.get("id"):
        return None
    with store.transaction(readonly=True) as cur:
        cur.execute(sql.READ_SUMMARY_VECTOR, (episode["id"], episode["space_id"], summary, key))
        row = cur.fetchone()
    if not row or not row["vector"]:
        return None
    try:
        return _vector_literal(vector_values(row["vector"]) or [], store.dim)
    except (TypeError, ValueError, OverflowError):
        return None


def summary_vector(embedder: Callable | None, summary: str | None, dimension: int) -> str | None:
    """The Episode summary's retrieval vector; None without a summary or an embedder. A
    provider failure is a ModelError so the stage retries it."""
    if embedder is None or not summary:
        return None
    try:
        return _vectors(embedder, [summary], dimension, scope="embedding.summary")[0]
    except LeaseLostError:
        raise
    except _InvalidEmbeddingError:
        raise ModelError("Invalid summary embedding") from None
    except Exception:
        raise ModelRequestError("Project evidence embedding unavailable") from None


def topic_item_content(kind: str, item: dict, *, repair: bool = False) -> str:
    """Only unchanged rows may supply the previous projection for a vector repair."""
    if kind != "experience":
        return item.get("content") or ""
    return experience_content(
        experience_card(item),
        manual_content=item.get("manual_content"),
        stored_content=item.get("content") if repair else None,
    )


def embedding_text(kind: str, item: dict, *, repair: bool = False) -> str:
    if kind == "decision":
        return decision_text(item)
    return topic_item_content(kind, item, repair=repair)


def ranked_topics(
    store: PostgresAddStore,
    episode: dict,
    embedder: Callable[[list[str]], list[list[float]]] | None = None,
    *,
    limit: int = config.TOPIC_RECALL_LIMIT,
    model_id: str | None = None,
    on_computed: Callable[[str], None] | None = None,
) -> tuple[list[tuple[float, dict]], bool]:
    """Rank the Space's Topic overviews using PostgreSQL text and vector indexes."""
    summary = str(episode.get("episode_summary") or "")
    terms = list(dict.fromkeys(re.findall(r"\w+", summary)))[: config.TOPIC_QUERY_TERMS]
    if not terms:
        return [], embedder is None
    query = " OR ".join(terms)
    vector = None
    if embedder is not None:
        vector = _stored_summary(store, episode, summary, model_id)
        if vector is None:
            try:
                vector = summary_vector(embedder, summary, store.dim)
            except ModelError as exc:
                logger.warning(
                    "Project memory overview embedding unavailable (%s)", type(exc).__name__
                )
            if vector and on_computed:
                on_computed(vector)
    space = episode["space_id"]  # the whole Space: Add does not narrow by domain
    # The shared topics.search_tsv is generated with the schema's text search configuration.
    text_config = getattr(store, "text_search_config", "simple")
    with store.transaction(readonly=True) as cursor:
        cursor.execute(sql.RANK_TOPICS_TEXT, (space, text_config, query, text_config, query, limit))
        lexical = cursor.fetchall()
        semantic = []
        if vector is not None:
            cursor.execute(sql.RANK_TOPICS_VECTOR, (space, vector, limit))
            semantic = cursor.fetchall()
    rankings = ([row["id"] for row in lane] for lane in (lexical, semantic))
    ranked = fuse_rankings(rankings, limit=limit)
    return [(score, {"id": tid}) for tid, score in ranked], vector is None


# The header and entry projections are independent of the Episode summary format.
PROJECTION_VERSION = 1


def projection_key(text: str, model_id: str | None, dimension: int) -> str | None:
    if not model_id or not model_id.strip():
        return None
    return digest([PROJECTION_VERSION, model_id, dimension, text])


PROJECTION_BATCH_SIZE = config.PROJECTION_BATCH_SIZE


class ProjectionCache:
    """Short-lived retry data for one runtime. Store no plaintext or vectors in add_jobs."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._rows: OrderedDict[tuple, tuple[float, str]] = OrderedDict()
        self._size = 0

    def get(self, key: tuple) -> str | None:
        with self._lock:
            saved = self._rows.get(key)
            if saved and saved[0] > monotonic():
                return saved[1]
        return None

    def put(self, key: tuple, vector: str) -> None:
        with self._lock:
            if previous := self._rows.pop(key, None):
                self._size -= len(previous[1])
            self._rows[key] = (monotonic() + config.PROJECTION_CACHE_SECONDS, vector)
            self._size += len(vector)
            # Vector literals are ASCII. Bound both payload bytes and key overhead.
            while (
                self._size > config.PROJECTION_CACHE_BYTES
                or len(self._rows) > config.PROJECTION_CACHE_ITEMS
            ):
                self._size -= len(self._rows.popitem(last=False)[1][1])


def _project(
    changeset: dict,
    embedder: Callable,
    texts: list[str],
    dimension: int,
    model_id: str | None,
    cache: ProjectionCache | None,
) -> dict[str, str]:
    owner = changeset.get("episode_id") or (changeset.get("attachment") or {}).get("key")
    space = changeset.get("space_id")
    keys = {}
    ready = {}
    pending = []
    for text in dict.fromkeys(texts):
        if cache and space and owner and (key := projection_key(text, model_id, dimension)):
            keys[text] = (space, owner, key)
            if vector := cache.get(keys[text]):
                ready[text] = vector
                continue
        pending.append(text)
    for start in range(0, len(pending), PROJECTION_BATCH_SIZE):
        remaining()
        batch = pending[start : start + PROJECTION_BATCH_SIZE]
        vectors = _vectors(embedder, batch, dimension, scope="embedding.projection")
        for text, vector in zip(batch, vectors, strict=True):
            ready[text] = vector
            if cache and text in keys:
                cache.put(keys[text], vector)
    return ready


def index_changeset(
    changeset: dict,
    embedder: Callable[[list[str]], list[list[float]]] | None,
    dimension: int,
    *,
    model_id: str | None = None,
    cache: ProjectionCache | None = None,
) -> dict:
    """Prepare projection vectors outside the database transaction."""
    if embedder is None or not changeset["topics"]:
        return changeset
    out = deepcopy(changeset)
    texts: list[str] = []
    destinations: list[tuple[dict, str]] = []
    batch = out.get("decision_batch")
    if batch:
        for key, row in batch["rows"].items():
            # A stored join target can change or disappear before commit.
            # Same-batch joins never need a standalone fallback vector.
            target = batch.get("joins", {}).get(key)
            if (target and target not in batch["snapshot"]) or key in batch.get(
                "joined_replays", {}
            ):
                continue
            if key not in batch["snapshot"] and not row.get("embedding"):
                texts.append(decision_text(row))
                destinations.append((row, "embedding"))
        for row in batch.get("retained", {}).values():
            if not row.get("embedding"):
                texts.append(decision_text(row))
                destinations.append((row, "embedding"))
    for edit in out["topics"]:
        topic = edit["topic"]
        basis = edit.get("basis") or {}
        if (
            not basis.get("id")
            or basis["id"] != topic.get("id")
            or basis.get("space_id") != out.get("space_id")
        ):
            basis = {}
        keys = basis.get("projection_keys") or {}
        originals = {row["id"]: row for row in basis.get("experiences") or []}
        edit.update(embedding_model_id=model_id, item_embeddings={})
        edit.pop("embedding", None)
        if not edit.get("topicless") and not edit.get("overview_done"):
            # No Topic row is written for unfiled entries: only their own vectors matter.
            header = "\n".join(
                topic[k] for k in ("topic_name", "topic_summary", "topic_description")
            )
            key = projection_key(header, model_id, dimension)
            if not key or key != basis.get("projection_key"):
                edit["projection_key"] = key
                texts.append(header)
                destinations.append((edit, "embedding"))
        # A model switch must cover current Decisions as well as the other entries.
        # Re-filed statements may still be absent from the Topic snapshot.
        refresh = model_id and model_id != topic.get("embedding_model_id")
        if batch and refresh:
            existing = {item["id"] for item in topic.get("decisions") or []}
            for key, row in batch["rows"].items():
                if topic["id"] not in row["topic_ids"]:
                    continue
                target = batch.get("joined_replays", {}).get(key, key)
                text = batch.get("replay_text", {}).get(target)
                if text and target not in existing:
                    texts.append(text)
                    destinations.append((edit["item_embeddings"], target))
                    existing.add(target)
        for kind, field in (
            ("decision", "decisions"),
            ("experience", "experiences"),
            ("timeline", "timeline"),
        ):
            if kind == "decision" and batch and not refresh:
                continue
            for item in topic.get(field) or []:
                unchanged = kind == "experience" and originals.get(item["id"]) == item
                text = embedding_text(kind, item, repair=unchanged)
                retired = item.get("archived") or (
                    kind == "experience" and experience_retired(item)
                )
                if text and not retired:
                    key = projection_key(text, model_id, dimension)
                    if not key or keys.get(item["id"]) != key:
                        texts.append(text)
                        destinations.append((edit["item_embeddings"], item["id"]))
                if kind != "decision" or retired or batch:
                    continue
                # Decision child rows are searchable too: new history rows and every conflict
                # (conflicts are rewritten whole) carry their own vector.
                children = [
                    (child_key(item["id"], "h", seq), row)
                    for seq, row in enumerate(item.get("history") or [], 1)
                    if not row.get("id")
                ] + [
                    (child_key(item["id"], "c", row.get("seq") or seq), row)
                    for seq, row in enumerate(item.get("conflicts") or [], 1)
                ]
                for key, row in children:
                    if row.get("content"):
                        texts.append(decision_text(row))
                        destinations.append((edit["item_embeddings"], key))
    if not texts:
        return out
    try:
        vectors = _project(out, embedder, texts, dimension, model_id, cache)
    except LeaseLostError:
        raise
    except Exception as exc:
        remaining()  # let cancellation and deadline failures reach the Worker
        logger.warning("Project memory projection embedding unavailable (%s)", type(exc).__name__)
        out["warnings"] = list(dict.fromkeys([*out["warnings"], "EMBEDDING_UNAVAILABLE"]))
        return out
    for (destination, key), text in zip(destinations, texts, strict=True):
        destination[key] = vectors[text]
    return out
