"""Scoped reads from the same PostgreSQL rows that Add commits."""

import re

from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeoutError
from contextlib import contextmanager, nullcontext
from contextvars import copy_context
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from threading import BoundedSemaphore
from time import monotonic
from types import SimpleNamespace
from typing import TypeVar

from memos.exceptions import MemOSError
from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.base import BaseProjectDB
from memos.project_dbs.exceptions import ProjectDBError, QueryAbortedError, SpaceNotFoundError
from memos.project_dbs.item import (
    AnyEntry,
    Decision,
    EntryStatus,
    Episode,
    Experience,
    Message,
    MessageRowHit,
    Timeline,
    TopicFilter,
)
from memos.project_dbs.lookup import execute_lookup, lookup_stage
from memos.project_dbs.message_rows import message_rank_terms
from memos.project_dbs.pool import db_context, db_deadline, execute_search, wait_for_capacity
from memos.project_dbs.postgres import EntryCandidate, PostgresProjectDB, SearchSavepoints
from memos.project_dbs.postgres_rows import load_entries_by_id
from memos.project_memory import evidence_reads
from memos.project_memory.add_layout import entry_item
from memos.project_memory.add_store import add_cursor, task_at
from memos.project_memory.index import Vector, terms
from memos.project_memory.message_keywords import (
    chinese_extractor,
    coverage_bonus,
    message_fulltext_query,
)
from memos.project_memory.search_ranking import (
    Candidate,
    CandidateTrace,
    lexical_score,
    rank_candidates,
)
from memos.project_memory.topic_projection import entry_snapshot, topic_snapshot
from memos.project_memory.types import as_list
from memos.project_memory.views import (
    ENTRY_FIELDS,
    SEARCH_WINDOW_SECONDS,
    budget,
    entry_view,
    parse_time_filter,
    topic_detail,
)


logger = get_logger(__name__)
_ENTRY_TOPIC_LIMIT = 6
_UNFILED_WEIGHT = 0.95
_MIN_ENTRY_SIMILARITY = 0.35
_PROJECT_VECTOR_MS = 140
_MESSAGE_VECTOR_MS = 150
_TURN_VECTOR_MS = 140
_EPISODE_QUERY_MS = 120
# Reserve up to one short query per remaining read on the same cursor.
# Split a smaller window evenly across the remaining reads.
_FOLLOWING_READ_MS = 45


class MissingSpaceError(LookupError):
    pass


class EvidenceUnavailableError(LookupError):
    pass


class RetrievalUnavailableError(MemOSError):
    """None of the requested reads completed successfully."""


@dataclass
class ChannelRead:
    """Inputs and completion status for one channel. The embedding is already resolved."""

    read_deadline: float
    vector: Vector | None = None
    partial: bool = False
    fallback: Callable[[], list[dict]] | None = None
    ranking: list[CandidateTrace] | None = None


_QueryVector = Vector | ChannelRead | None
_ReadResult = TypeVar("_ReadResult")


@dataclass(frozen=True)
class Scope:
    tenant: str | None
    spaces: tuple[str, ...] | None
    empty: bool = False

    def params(self) -> dict:
        return {
            "tenant": self.tenant,
            "spaces": None if self.spaces is None else list(self.spaces),
        }


@dataclass
class Hit:
    group: str
    data: dict
    score: float
    current_session: bool = False
    bucket: dict | None = None
    entries: tuple["Hit", ...] = ()
    # Private evidence for the selected family only. Never put quotes in the response.
    decision: Decision | None = None

    @property
    def key(self) -> tuple:
        scope = self.bucket["cube_id"] if self.bucket is not None else self.data.get("space_id", "")
        return self.group, scope, self.data["id"]


def _topic_priority(roots, entries):
    def priority(tid):
        root = roots.get(tid, (0, 0, None))
        score, rank, _ = max([root, *entries[tid]], key=lambda hit: hit[:2])
        return -score, -rank, tid

    return priority


def _rank_project_roots(
    hits: list[Hit], scores: list[float], filed_count: int, limit: int, reserved: int | None
) -> list[Hit]:
    """Rank Topic groups and standalone entries without changing their public scores."""
    if not filed_count or filed_count == len(hits):
        return hits

    # Stable ties favor Topics, which precede the unfiled entries in hits.
    order = sorted(range(len(hits)), key=scores.__getitem__, reverse=True)
    if filed_count < limit < len(hits):
        # Keep the existing diversity and decision choices for the slots won by
        # unfiled entries. Each winner still ranks by its own weighted score.
        winners = {i for i in order[:limit] if i < filed_count}
        unfiled_slots = limit - len(winners)
        winners.update(range(filed_count, filed_count + unfiled_slots))
        order.sort(key=lambda i: i not in winners)
    elif reserved is not None and order.index(reserved) >= limit:
        # A multi-space decision or its parent can fall below K after merging.
        order.remove(reserved)
        order.insert(limit - 1, reserved)
    return [hits[i] for i in order]


@dataclass
class _TopicSelection:
    """Fully loaded search results. No cursor is needed for public projections."""

    ids: list[str]
    roots: dict
    topics: dict
    entries: dict
    unfiled: list
    preferred: str | None
    parent: str | None

    def render(
        self, params: dict, threshold: float, trace: list[CandidateTrace] | None
    ) -> list[Hit]:
        ids, roots, topics = self.ids, self.roots, self.topics
        entries, unfiled = self.entries, self.unfiled
        preferred, parent = self.preferred, self.parent
        priority = _topic_priority(roots, entries)
        hits = []
        root_scores = []
        reserved = None
        for tid in ids:
            topic = topics[tid]
            score, rank, _ = priority(tid)
            root_scores.append(-score)
            if tid == parent:
                reserved = len(hits)
            related = tuple(
                Hit(
                    row["kind"] + "s",
                    _search_entry(row["entry"], topic, strength),
                    entry_rank,
                    decision=row["entry"] if row["kind"] == "decision" else None,
                )
                for strength, entry_rank, row in entries[tid][:_ENTRY_TOPIC_LIMIT]
                if strength >= threshold
            )
            if params["filters"] and not any(
                condition.matches(topic.create_time, topic.update_time)
                for condition in params["filters"]
            ):
                # Keep the matching entries together without exposing the filtered topic.
                first, *remaining = related
                hits.append(Hit(first.group, first.data, -rank, entries=tuple(remaining)))
                continue
            data = {
                "id": tid,
                "space_id": topic.space_id,
                "topic_name": topic.topic_name,
                "topic_description": topic.topic_description,
                "content": topic.topic_summary,
                "create_time": topic.create_time.isoformat(),
                "update_time": topic.update_time.isoformat(),
                "user_ids": sorted({user for source in topic.sources for user in source.user_ids}),
                "relativity": -score,
                "sources": [_search_source(source) for source in topic.sources],
            }
            current = tid in roots and roots[tid][2]["current"]
            hits.append(Hit("topics", data, -rank, current, entries=related))
        # Entries not filed into any Topic yet are returned as themselves, not under a Topic:
        # they have no topic name or summary to stand for, and hiding them would make a staged
        # Episode's conclusions unreachable until Formation runs.
        for strength, entry_rank, row in unfiled[: params["k"]]:
            if strength < threshold:
                continue
            if params["filters"] and not any(
                condition.matches(row["entry"].create_time, row["entry"].update_time)
                for condition in params["filters"]
            ):
                continue
            root_scores.append(strength * _UNFILED_WEIGHT)
            if preferred and parent is None and row["id"] == preferred:
                reserved = len(hits)
            hits.append(
                Hit(
                    row["kind"] + "s",
                    _search_entry(
                        row["entry"], SimpleNamespace(space_id=row["space_id"]), strength
                    ),
                    entry_rank,
                    decision=row["entry"] if row["kind"] == "decision" else None,
                )
            )
        hits = _rank_project_roots(hits, root_scores, len(ids), params["limit"], reserved)
        if trace is not None:
            visible = {
                (hit.group, hit.data["id"]) for root in hits for hit in (root, *root.entries)
            }
            for c in trace:
                if (c.group, c.key) in visible:
                    c.reason = "root_limit"
        return hits


def _topic_row(hit, semantic):
    """A topic hit as the row the ranking reads: measure is the distance for vectors."""
    return {
        "id": hit.topic.id,
        "space_id": hit.topic.space_id,
        "kind": "topic",
        "current": hit.in_conversation,
        "measure": 1 - hit.score if semantic else hit.score,
        "topic": hit.topic,
    }


def _entry_row(hit, semantic):
    if isinstance(hit, EntryCandidate):
        return {
            "id": hit.entry_id,
            "space_id": hit.space_id,
            "group_id": hit.topic_id,
            "kind": hit.entry_type,
            "current": False,
            "measure": 1 - hit.score if semantic else hit.score,
        }
    entry = hit.entry
    return {
        "id": entry.id,
        "space_id": entry.space_id,
        "topic_ids": list(entry.topic_ids),
        # The Topic (or per-Space unfiled bucket) this hit was ranked under; None when the
        # entry is not filed into any Topic yet.
        "group_id": hit.topic_id,
        "kind": entry.entry_type,
        "current": False,  # the current-conversation boost is for topics only
        "measure": 1 - hit.score if semantic else hit.score,
        "entry": entry,
    }


def _ranked(db: BaseProjectDB, cur, kind, params, *, semantic=False):
    """The ranked rows of one lane: the storage search of `kind` (full text, or vector with
    semantic)."""
    spaces, session = params["spaces"], params["session"]
    query = params["vector"] if semantic else params["query"]
    if kind == "topic":
        search = db.search_topics_by_embedding if semantic else db.search_topics_by_fulltext
        hits = search(
            cur,
            spaces,
            query,
            filters=params["filters"],
            top_k=params["k"],
            conversation_id=session,
        )
        return [_topic_row(hit, semantic) for hit in hits]
    if kind == "entry":
        search = db.search_entries_by_embedding if semantic else db.search_entries_by_fulltext
        # Avoid fetching full cards and histories that _semantic_rows would discard.
        options = {}
        if isinstance(db, PostgresProjectDB):
            options["_candidates_only"] = True
            if semantic:
                options["min_score"] = _MIN_ENTRY_SIMILARITY
        hits = search(
            cur, spaces, query, top_k=params["entry_candidates"],
            per_topic=params.get("per_topic", _ENTRY_TOPIC_LIMIT),
            per_unfiled_space=params.get("per_unfiled_space"),
            entry_types=params["entry_types"], conversation_id=session, filters=params["filters"],
            topic_ids=params.get("topic_ids"), **options,
        )  # fmt: skip
        return [_entry_row(hit, semantic) for hit in hits]
    raise ValueError(f"Unknown recall lane {kind}")


def _semantic_rows(db, cur, kind, params):
    rows = _ranked(db, cur, kind, params, semantic=True)
    return [r for r in rows if 1 - r["measure"] >= _MIN_ENTRY_SIMILARITY]


@dataclass
class _EntryLane:
    """Keep the original rank order and bucket expansions separate until details arrive."""

    rows: list[dict]
    unfiled: list[dict] = dataclass_field(default_factory=list)
    mixed: list[dict] = dataclass_field(default_factory=list)
    partial: bool = False

    def batches(self) -> tuple[list[dict], ...]:
        return self.rows, self.unfiled, self.mixed

    def attach(self, entries: dict[str, AnyEntry]) -> None:
        for batch in self.batches():
            batch[:] = [row for row in batch if row["id"] in entries]
            for row in batch:
                entry = entries[row["id"]]
                row.update(
                    entry=entry,
                    topic_ids=list(entry.topic_ids),
                    kind=entry.entry_type,
                    space_id=entry.space_id,
                )

    def merged(self, params: dict, *, semantic: bool) -> list[dict]:
        rows = self.rows
        if not self.unfiled and not self.mixed:
            return rows
        expand = params["unfiled_decision_limit"] > _ENTRY_TOPIC_LIMIT
        buckets = defaultdict(list)
        for i, row in enumerate(rows):
            if row["group_id"] is None:
                buckets[row["space_id"]].append(i)
        seen = {row["id"] for row in rows}
        for row in self.unfiled:
            if row["topic_ids"] or row["id"] in seen:
                continue
            score = _match_score(row, semantic)
            if semantic and score < _MIN_ENTRY_SIMILARITY:
                continue
            if expand:
                rows.append(row)
            elif score >= params["threshold"] and (indices := buckets.get(row["space_id"])):
                # Preserve the original per-Space cap and keep all reports if the rule is weak.
                rows[indices[-1]] = row
        seen = {r["id"] for r in rows}
        for row in self.mixed:
            if row["id"] in seen:
                continue
            if semantic and 1 - row["measure"] < _MIN_ENTRY_SIMILARITY:
                continue
            seen.add(row["id"])
            rows.append(row)
        return rows


class _SerialReads:
    """One repeatable-read transaction per group, one savepoint per search."""

    def __init__(self, db: BaseProjectDB, cur, vector: _QueryVector):
        self.db = db
        self.cur = cur
        self.batch = SearchSavepoints(cur) if isinstance(db, PostgresProjectDB) else None
        self.state = (
            vector
            if isinstance(vector, ChannelRead)
            else ChannelRead(monotonic() + budget(SEARCH_WINDOW_SECONDS), vector)
        )

    def available(self, now: float, following: int = 0) -> float:
        remaining = max(0.0, self.state.read_deadline - now)
        if following:
            reserve = min(budget(_FOLLOWING_READ_MS / 1000), remaining / (following + 1))
            remaining -= following * reserve
        return remaining

    def read(
        self,
        call: Callable[..., _ReadResult],
        timeout_ms: int,
        *,
        semantic: bool = False,
        following: int = 0,
        propagate_invalid: bool = False,
    ) -> _ReadResult | None:
        vector = self.state.vector
        args = ()
        if semantic:
            if vector is None:
                return None
            args = (vector.values,)
        now = monotonic()
        remaining = self.available(now, following)
        if not remaining:
            return None
        # Recompute on every read. Unused time stays available to the next SQL.
        duration = min(remaining, budget(timeout_ms / 1000))
        try:
            with db_deadline(now + duration):
                block = (
                    self.batch.read(duration * 1000)
                    if self.batch is not None
                    else self.db.savepoint(self.cur, duration * 1000)
                )
                with block:
                    return call(self.cur, *args)
        except (QueryAbortedError, TimeoutError, ValueError) as exc:
            # A shared batch may need to isolate invalid models by lane.
            if propagate_invalid and isinstance(exc, ValueError):
                raise
            logger.warning("Project search read unavailable (%s)", type(exc).__name__)
            return None

    def check_results(self, text: tuple, vectors: tuple) -> bool:
        """An empty list is a successful read. None means a read was unavailable."""
        results = text + vectors if self.state.vector is not None else text
        if all(result is None for result in results):
            raise RetrievalUnavailableError("All channel reads failed")
        self.state.partial = any(result is None for result in results)
        return self.state.partial


def _match_score(row, semantic):
    measure = row["measure"]
    return 1 - measure if semantic else lexical_score(measure)


def _extend_unfiled_decisions(db, cur, params, lane, *, semantic):
    """Keep the existing decision supplement even when the initial search widens."""
    rows = lane.rows
    expand = params["unfiled_decision_limit"] > _ENTRY_TOPIC_LIMIT
    buckets = defaultdict(list)
    for i, row in enumerate(rows):
        if row["group_id"] is None:
            buckets[row["space_id"]].append(i)
    spaces = [
        space
        for space, indices in buckets.items()
        if len(indices) >= _ENTRY_TOPIC_LIMIT
        and (expand or not any(rows[i]["kind"] == "decision" for i in indices))
    ]
    if not spaces:
        return
    extra = {
        **params,
        "spaces": spaces,
        "entry_types": ["decision"],
        "per_topic": params["unfiled_decision_limit"] if expand else 1,
    }
    with db.savepoint(cur, budget(75)):
        candidates = _ranked(db, cur, "entry", extra, semantic=semantic)
    lane.unfiled = [r for r in candidates if r["group_id"] is None]


def _extend_mixed_topics(db, cur, params, lane, *, semantic):
    """Only mixed, full Topics can hide Decisions behind other entry types."""
    rows = lane.rows
    counts = Counter(r["group_id"] for r in rows if r["group_id"])
    topics = {
        r["group_id"]
        for r in rows
        if r["kind"] != "decision" and counts[r["group_id"]] >= _ENTRY_TOPIC_LIMIT
    }
    if params["unfiled_decision_limit"] <= _ENTRY_TOPIC_LIMIT:
        topics.difference_update(r["group_id"] for r in rows if r["kind"] == "decision")
    if not topics:
        return
    extra = {**params, "entry_types": ["decision"], "topic_ids": sorted(topics)}
    with db.savepoint(cur, budget(45)):
        candidates = _ranked(db, cur, "entry", extra, semantic=semantic)
    lane.mixed = [r for r in candidates if r["group_id"] in topics]


def _entry_candidates(db, cur, params, vector=None):
    """Each entry search can expand its own full buckets as soon as its first hits arrive."""
    semantic = vector is not None
    if semantic:
        params = {**params, "vector": vector}
    # Only widen the initial mixed search. Decision-only reads keep their own limits.
    initial = {**params, "per_unfiled_space": max(_ENTRY_TOPIC_LIMIT, params["limit"])}
    if semantic:
        rows = _semantic_rows(db, cur, "entry", initial)
    else:
        rows = _ranked(db, cur, "entry", initial)
    lane = _EntryLane(rows)
    # A full mixed bucket can hide its only matching rule even for top_k=1.
    for extend in (_extend_unfiled_decisions, _extend_mixed_topics):
        try:
            extend(db, cur, params, lane, semantic=semantic)
        except QueryAbortedError:
            lane.partial = True  # Preserve ordinary mixed results on timeout.
    return lane


def _load_entry_lanes(
    reads: _SerialReads, lexical: _EntryLane | None, semantic: _EntryLane | None
) -> tuple[_EntryLane | None, _EntryLane | None]:
    """Fetch each authorized root and its history once on the exporting snapshot."""
    lanes = (lexical, semantic)
    keys = [
        dict.fromkeys(row["id"] for batch in lane.batches() for row in batch) if lane else {}
        for lane in lanes
    ]
    ids = list(keys[0] | keys[1])
    if not ids:
        return lanes

    def fetch(group, *, shared=False):
        return reads.read(
            lambda cur: load_entries_by_id(cur, group, reads.db.schema),
            240,
            propagate_invalid=shared,
        )

    try:
        entries = fetch(ids, shared=bool(all(keys) and keys[0] != keys[1]))
        details = (entries, entries)
    except ValueError:
        # Only retry strict subsets on invalid data, never on timeout.
        details = tuple(fetch(list(group)) if len(group) < len(ids) else None for group in keys)

    def attach(lane, group, entries):
        if not group:
            return lane
        if entries is None:
            return None
        lane.attach(entries)
        return lane

    return attach(lexical, keys[0], details[0]), attach(semantic, keys[1], details[1])


def _reserve_decision(rows, slots, threshold, preferred=None):
    """Keep one matching active rule within the existing budget, without changing scores."""
    if not 0 < slots < len(rows):
        return
    for index, (score, _, row) in enumerate(rows):
        if score < threshold or row["kind"] != "decision":
            continue
        if preferred is not None and row["id"] != preferred:
            continue
        if row["entry"].status == EntryStatus.ACTIVE:
            if index >= slots:
                rows.insert(slots - 1, rows.pop(index))
            break


def _diverse_entries(rows, limit, similarities):
    """Select into the existing slots. Keep original scores and stable ties."""
    if not similarities or not 0 < limit < len(rows):
        return rows
    pool = list(rows)
    selected = []
    penalty = defaultdict(float)
    while len(selected) < limit:
        best = max(pool, key=lambda r: r[0] * (1 - 0.2 * penalty[r[2]["id"]]))
        pool.remove(best)
        selected.append(best)
        for _, _, other in pool:
            if other["kind"] == "decision" and other["entry"].conflicts:
                continue
            key = other["id"]
            cosine = similarities.get(tuple(sorted((key, best[2]["id"]))), 0)
            # Only discount close neighbours. Two decisions from the same
            # message can express unrelated obligations.
            penalty[key] = max(penalty[key], (cosine - 0.7) / 0.3)
    return selected + pool


def _rank_topics(lexical, semantic, threshold, trace, project_peak):
    candidates = {}
    for rows, lane in ((lexical, "text"), (semantic, "vector")):
        for rank, row in enumerate(rows, 1):
            key = row["id"]
            if key not in candidates:
                candidates[key] = Candidate(row["kind"] + "s", row, signals={})
            candidates[key].add(lane, _match_score(row, lane == "vector"), rank)
    ordered = rank_candidates(candidates, threshold, project_peak=project_peak)
    if trace is not None:
        trace.extend(CandidateTrace.capture(c, rank) for rank, c in enumerate(ordered, 1))
    return [(c.score, c.rrf, c.item) for c in ordered]


def _protect_decision(ids, ranked, params, cutoff):
    """Reserve at most the last root slot for a competitive active decision.

    Work before the expanded Topic cutoff. A rule must be within the same
    20% margin already allowed for diversity, and pass the normal threshold.
    """
    limit = params["limit"]
    if len(set(params["spaces"])) < 2 or not limit or len(ids) < limit:
        return None, None
    for score, _, row in ranked:
        if score < max(params["threshold"], 0.8 * cutoff):
            break
        if row["kind"] != "decision" or row["entry"].status != EntryStatus.ACTIVE:
            continue
        if not row["topic_ids"]:
            if row["group_id"] is not None or (
                params["filters"]
                and not any(
                    f.matches(row["entry"].create_time, row["entry"].update_time)
                    for f in params["filters"]
                )
            ):
                continue
            return row["id"], None
        # A rule attached to several topics needs just one visible parent.
        parent = next((tid for tid in ids if tid in row["topic_ids"]), None)
        if parent is not None:
            position = ids.index(parent)
            if position >= limit:
                ids.insert(limit - 1, ids.pop(position))
            return row["id"], parent
    return None, None


def _trace_shortlist(trace, root_ranks, ids, preferred, limit, threshold):
    """Mark the first cutoff. Kept rows are reconciled with the response after mixing."""
    shortlisted = set(ids)
    for c in trace:
        if c.group == "topics":
            c.root_rank = root_ranks.get(c.key)
            if c.root_rank:
                c.reason = "time_filter" if c.key in shortlisted else "topic_limit"
        elif c.score >= threshold:
            c.parent = min(
                c.topic_ids,
                key=lambda tid: root_ranks.get(tid, float("inf")),
                default=None,
            )
            c.root_rank = root_ranks.get(c.parent)
            c.reason = "topic_limit" if c.parent and c.parent not in shortlisted else "entry_limit"
            if c.key == preferred:
                c.reserved = c.root_rank is None or c.root_rank > limit


def _entries(topic):
    return [*topic.decisions, *topic.experiences, *topic.timeline]


def _entry_payload(entry: AnyEntry) -> dict:
    item = entry_item(entry)
    if entry.entry_type == "decision":
        item["update_time"] = entry.update_time.isoformat()
    if entry.entry_type == "experience":
        item["version"] = entry.version
    return item


def _snapshot(topic, entries=None):
    """Project the stored topic timestamps and selected entries into the read snapshot."""
    row = {
        "id": topic.id,
        "topic_name": topic.topic_name,
        "topic_summary": topic.topic_summary,
        "topic_description": topic.topic_description,
        "create_time": topic.create_time,
        "update_time": topic.update_time,
        "sources": [source.model_dump(mode="json", exclude_unset=True) for source in topic.sources],
        **{field: [] for field in ENTRY_FIELDS.values()},
    }
    for entry in _entries(topic) if entries is None else entries:
        row[ENTRY_FIELDS[entry.entry_type]].append(_entry_payload(entry))
    return topic_snapshot(row).model_dump(exclude_none=True)


def _in_scope(scope, item):
    """Whether a topic or entry read by id lies in the scope's spaces."""
    return scope.spaces is None or item.space_id in scope.spaces


def _header(snapshot):
    return {k: v for k, v in snapshot.items() if k not in ENTRY_FIELDS.values()}


def _items(snapshot):
    return [(kind, item) for kind, field in ENTRY_FIELDS.items() for item in snapshot[field]]


def _search_source(evidence) -> dict:
    source = {"conversation_id": evidence.conversation_id, "user_ids": evidence.user_ids}
    if message_id := getattr(evidence, "message_id", None):
        source["message_id"] = message_id
    return source


def _search_statement(card, evidence=None) -> dict:
    data = {
        "content": card.content,
        "create_time": card.create_time.isoformat(),
        "user_ids": card.user_ids,
    }
    if evidence is not None:
        name = getattr(evidence, "author_name", None)
        role = getattr(evidence, "author_role", None)
        if name:
            data["speaker"] = f"{name} ({role})" if role else name
    return data


def _search_conflicts(cards) -> list[dict]:
    return [
        {
            **_search_statement(card, card.source),
            "id": card.id,
            "chat_time": card.chat_time.isoformat(),
            **({"speaker": ", ".join(card.user_ids)} if card.confirmations else {}),
            "sources": [_search_source(s) for s in card.member_sources],
        }
        for card in cards
    ]


def _search_entry(entry, topic, score: float) -> dict:
    source = entry.extra.sources[0] if isinstance(entry, Decision) and entry.extra.sources else None
    data = {
        **_search_statement(entry, source),
        "id": entry.id,
        "topic_ids": list(entry.topic_ids),
        "space_id": topic.space_id,
        "relativity": score,
    }
    extra = entry.extra
    if isinstance(entry, Decision):
        data.update(status=0, chat_time=entry.chat_time.isoformat())
        if len(entry.user_ids) > 1 and any(
            getattr(s, "type", None) == "confirmation" for s in extra.sources
        ):
            data["speaker"] = ", ".join(extra.user_labels.get(u, u) for u in entry.user_ids)
        if entry.history:
            data["history"] = [
                {
                    **_search_statement(card, card.source),
                    **({"speaker": ", ".join(card.user_ids)} if card.confirmations else {}),
                    "id": card.id,
                    "chat_time": card.chat_time.isoformat(),
                    "reason": card.reason or None,
                    **({"conflicts": _search_conflicts(card.conflicts)} if card.conflicts else {}),
                    "sources": [_search_source(s) for s in card.member_sources],
                    "change_sources": [_search_source(card.change_source)]
                    if card.change_source
                    else [],
                }
                for card in entry.history
            ]
        if entry.conflicts:
            data["conflicts"] = _search_conflicts(entry.conflicts)
    elif isinstance(entry, Timeline):
        data["chat_time"] = entry.chat_time.isoformat()
    elif isinstance(entry, Experience):
        # Keep the same lifecycle calculation as the detail view.
        view = entry_view("experience", entry_item(entry), False)
        data.update(
            content=extra.card.summary(),
            task_intent=extra.card.task,
            exp_status=extra.exp_status,
            confidence=extra.confidence,
            lifecycle=view["lifecycle"],
        )
    data["sources"] = [_search_source(source) for source in extra.sources]
    return data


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


def _evidence_terms(text: str) -> set[str]:
    words = {
        word.removesuffix("s") if len(word) > 3 and not word.endswith(("ss", "us", "is")) else word
        for word in terms(text)
    }
    return {re.sub(r"(?:ations?|ating|ated|ate)$", "at", word) for word in words}


_POLICY_QUERY = re.compile(
    r"\b(?:current|standing|team[- ]wide|project[- ]wide|repo(?:sitory)?[- ]wide)\b.{0,75}"
    r"\b(?:policy|policies|rules?|conventions?|standards?)\b|"
    r"(?:现行|团队|项目|仓库)(?:的|通用|统一){0,2}(?:约定|规则|规范)",
    re.IGNORECASE,
)
_TEAM_STATEMENT = re.compile(
    r"\b(?:maintainers?|we agreed|it was decided|from now on|from here on|going forward|"
    r"we all|all of us|every (?:new|public)|everyone|any future|no longer|convention changed|"
    r"reviewers? (?:require|send|ask|hold)|reviewers? bounced|team now)\b|"
    r"(?:维护者|团队决定|一致同意|此后|从今以后|今后|以后都|所有成员|统一要求)",
    re.IGNORECASE,
)
_POLICY_CHANGE = re.compile(
    r"\b(?:from now on|from here on|going forward|we agreed|it was (?:agreed|decided)|"
    r"(?:rule|convention|policy) changed|(?:team|maintainers) now|no longer|"
    r"(?:word|message) from the maintainers|reviewers? bounced)\b|"
    r"(?:改为|统一改成|调整为|约定变更|从现在起|不再|此后|从今以后)",
    re.IGNORECASE,
)
_ONE_OFF = re.compile(
    r"\b(?:(?:for|on) this (?:one|branch|change|patch|pr)|this time|for now|"
    r"on my (?:machine|branch)|my own|in my (?:editor|ide)|my editor|while i'm on a branch)\b|"
    r"(?:仅限本次|这次|本次|当前分支|我个人|我的本机|我本地|我的编辑器)",
    re.IGNORECASE,
)
_HISTORICAL_POLICY_QUERY = re.compile(
    r"\b(?:exceptions?|one-off|personal overrides?|histor(?:y|ical))\b|例外|历史", re.IGNORECASE
)
_POLICY_STOP_WORDS = frozenset(
    {
        "a",
        "about",
        "and",
        "are",
        "covering",
        "for",
        "in",
        "of",
        "on",
        "or",
        "the",
        "to",
        "versus",
        "what",
        "which",
    }
)


def _policy_focus(query: str) -> str:
    match = list(_POLICY_QUERY.finditer(query))
    return query[match[-1].end() :].strip(" .:：?!？。") if match else ""


def _policy_facets(focus: str) -> list[set[str]]:
    return [
        words
        for phrase in re.split(r"[,;，；、\n]+", focus, maxsplit=7)
        if (
            words := _evidence_terms(re.split(r"\b(?:versus|vs\.?)\s+", phrase, maxsplit=1)[0])
            - _POLICY_STOP_WORDS
        )
    ]


def _policy_choices(
    candidates: list[tuple[float, Message, set[str]]], facets: list[set[str]]
) -> list[int]:
    """Pick a source for each named rule. A quoted one-off is weak evidence of standing policy."""
    users = {i: row for i, (_, row, _) in enumerate(candidates) if row.role == "user"}
    if not facets or not users:
        return []
    dates = {i: row.chat_time.timestamp() for i, row in users.items()}
    first, last = min(dates.values()), max(dates.values())
    sentences = {
        i: [
            (sentence, _evidence_terms(sentence))
            for sentence in re.split(r"(?<=[.!?。！？])\s+|\n+", row.content)
        ]
        for i, row in users.items()
    }
    picked = []
    for facet in facets:
        best = []
        for i, parts in sentences.items():
            overlap = candidates[i][2] & facet
            if len(overlap) < min(2, len(facet)):
                continue
            best_sentence = max(parts, key=lambda part: len(part[1] & facet))[0]
            one_off = bool(_ONE_OFF.search(best_sentence))
            official = bool(
                _TEAM_STATEMENT.search(best_sentence) or _TEAM_STATEMENT.search(users[i].content)
            )
            changed = bool(_POLICY_CHANGE.search(best_sentence))
            recency = (dates[i] - first) / max(last - first, 1)
            priority = (
                len(overlap) / len(facet)
                + 0.25 * official
                + 0.50 * changed
                + 0.22 * recency
                - 0.85 * one_off
            )
            best.append((priority, candidates[i][0], -i, i))
        if best:
            picked.append(max(best)[-1])
    return list(dict.fromkeys(picked))


def _row_messages(
    hits: list[tuple[float, MessageRowHit]],
    limit: int,
    query: str,
    trace=None,
    *,
    keywords: tuple[str, ...] = (),
) -> list[dict]:
    """Choose original fragments that cover different parts of the query."""
    best = {}
    for score, hit in hits:
        row = hit.row
        key = (row.project_id, row.conversation_key, row.message_seq)
        if trace is not None:
            trace[row.id].reason = "chunk_dedup" if key in best else "message_limit"
        best.setdefault(key, (score, row))
    query_words = _evidence_terms(query)
    candidates = dict(
        enumerate((score, row, _evidence_terms(row.content)) for score, row in best.values())
    )
    focus = _policy_focus(query)
    facets = _policy_facets(focus)
    policy = _policy_choices(list(candidates.values()), facets)[:limit]
    if policy and len(policy) == len(facets) and not _HISTORICAL_POLICY_QUERY.search(focus):
        # Once each requested rule has a source, keep mixed-scope messages only if
        # they also announce a lasting change. Pure exceptions add conflicting context.
        before = candidates
        candidates = {
            index: item
            for index, item in candidates.items()
            if index in policy
            or not (_ONE_OFF.search(item[1].content) and not _POLICY_CHANGE.search(item[1].content))
        }
        if trace is not None:
            for index in before.keys() - candidates.keys():
                trace[before[index][1].id].reason = "policy_filter"
    frequency = Counter(word for _, _, words in candidates.values() for word in words & query_words)
    weights = {word: 1 / count for word, count in frequency.items()}
    # Compute once per candidate, outside the iterative diversity pass.
    bonuses = {i: coverage_bonus(row.content, keywords) for i, (_, row, _) in candidates.items()}
    covered: set[str] = set()
    selected = []
    emitted: set[tuple[str, str]] = set()
    similarity = dict.fromkeys(candidates, 0.0)
    while candidates and len(selected) < limit:

        def priority(index):
            score, row, words = candidates[index]
            overlap = words & query_words
            gain = sum(weights[word] for word in sorted(overlap - covered))
            novelty = gain / (1 + gain)
            source = 0.06 if row.role in {"user", "tool"} else 0
            return score + bonuses[index] + 0.32 * novelty + source - 0.24 * similarity[index]

        index = policy.pop(0) if policy else max(candidates, key=priority)
        score, row, words = candidates.pop(index)
        key = (row.project_id, " ".join(row.content.split()))
        if trace is not None:
            trace[row.id].reason = "content_dedup" if key in emitted else "echo"
        if key in emitted:
            continue
        selected.append((score, row))
        emitted.add(key)
        covered.update(words & query_words)
        for i, (_, _, future) in candidates.items():
            similarity[i] = max(similarity[i], len(words & future) / max(1, len(words | future)))
    return [
        {
            "message_id": row.message_id,
            "conversation_id": row.conversation_key,
            "content": row.content,
            "relativity": min(1.0, max(0.0, score)),
        }
        for score, row in selected
    ]


def _episode_view(episode: Episode) -> dict:
    created = episode.create_time or episode.first_chat_time
    return {
        "id": episode.id,
        "space_id": episode.space_id,
        "topic_ids": list(episode.topic_ids),
        "content": episode.episode_summary or "",
        "create_time": created.isoformat(),
    }


def _rank_episodes(lexical, semantic, limit, threshold, state):
    candidates = {}
    for hits, lane in ((lexical, "text"), (semantic, "vector")):
        for rank, hit in enumerate(hits or (), 1):
            key = hit.episode.id
            if key not in candidates:
                candidates[key] = Candidate(
                    "episodes", hit.episode, signals={} if state.ranking is not None else None
                )
            score = lexical_score(hit.score) if lane == "text" else hit.score
            candidates[key].add(lane, score, rank)
    ordered = rank_candidates(candidates, threshold)
    if state.ranking is not None:
        trace = []
        for rank, c in enumerate(ordered, 1):
            row = CandidateTrace.capture(c, rank)
            if c.score >= threshold:
                row.reason = "echo" if rank <= limit else "episode_limit"
            trace.append(row)
        state.ranking = trace
    return [
        {**_episode_view(c.item), "relativity": min(1.0, c.score)}
        for c in ordered[:limit]
        if c.score >= threshold
    ]


def _rank_messages(lexical, semantic, limit, threshold, query, state, turns=(), *, keywords):
    candidates = {}
    for hits, lane in ((lexical, "text"), (semantic, "vector"), (turns, "turn")):
        for rank, hit in enumerate(hits or (), 1):
            key = hit.row.id
            if key not in candidates:
                candidates[key] = Candidate(
                    "messages", hit, signals={} if state.ranking is not None else None
                )
            score = lexical_score(hit.score) if lane == "text" else hit.score
            candidates[key].add(lane, score, rank)
    ordered = rank_candidates(candidates, threshold)
    hits = [(c.score, c.item) for c in ordered if c.score >= threshold]
    if state.ranking is None:
        return _row_messages(hits, limit, query, keywords=keywords)
    trace = {c.item.row.id: CandidateTrace.capture(c, rank) for rank, c in enumerate(ordered, 1)}
    selected = _row_messages(hits, limit, query, trace, keywords=keywords)
    state.ranking = list(trace.values())
    return selected


class RetrievalStore:
    def __init__(self, db: BaseProjectDB):
        self.db = db
        chinese_extractor()  # Warm Jieba at service startup, before any timed reads.
        # Never enqueue work behind the parent readers that must join it.
        size = db.pool.maxconn if isinstance(db, PostgresProjectDB) else 20
        workers = min(8, max(1, size // 4))
        self._vectors = ThreadPoolExecutor(workers, thread_name_prefix="project-vector-read")
        self._vector_slots = BoundedSemaphore(workers)

    def close(self) -> None:
        """The caller owns the database."""
        self._vectors.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def _serial_vector_count(state: ChannelRead, sibling: Future | None) -> int:
        """A failed parallel checkout sends both vector reads back to the main cursor."""
        if state.vector is None:
            return 0
        if sibling is None:
            return 2
        # Check again before each text read. Never wait for the parallel group here.
        if sibling.done() and sibling.exception() is None and sibling.result() is None:
            return 2
        return 0

    @staticmethod
    def _vector_group(reads: _SerialReads, params: dict) -> tuple:
        db = reads.db
        detail_reads = int(reads.batch is not None)
        topics = reads.read(
            lambda c, v: _semantic_rows(db, c, "topic", {**params, "vector": v}),
            _PROJECT_VECTOR_MS,
            semantic=True,
            following=1 + detail_reads,
        )
        entries = reads.read(
            lambda c, v: _entry_candidates(db, c, params, v),
            _PROJECT_VECTOR_MS,
            semantic=True,
            following=detail_reads,
        )
        return topics, entries

    def _start_vectors(self, reads: _SerialReads, params: dict) -> Future | None:
        """Try one sibling transaction. No spare capacity means serial reads on the parent."""
        state = reads.state
        if state.vector is None or monotonic() >= state.read_deadline:
            return None
        postgres = isinstance(self.db, PostgresProjectDB)
        if postgres and not self.db.pool.has_spare_capacity():
            return None
        if not self._vector_slots.acquire(blocking=False):
            return None

        def run():
            reading = False
            try:
                with (
                    db_context("search_project"),
                    db_deadline(state.read_deadline),
                    wait_for_capacity(0),
                    self.db.transaction(budget(240)) as cur,
                ):
                    if snapshot is not None:
                        execute_search(cur, "import_snapshot", sql.IMPORT_SNAPSHOT, (snapshot,))
                    reading = True
                    return self._vector_group(_SerialReads(self.db, cur, state), params)
            except Exception as exc:
                # Only retry setup failures on the original snapshot. Never
                # replay a vector query that has already started.
                if reading:
                    raise
                if not isinstance(exc, ProjectDBError):
                    logger.warning("Project parallel reader setup failed (%s)", type(exc).__name__)
                return None

        try:
            snapshot = None
            if postgres:
                execute_search(reads.cur, "export_snapshot", sql.EXPORT_SNAPSHOT)
                snapshot = reads.cur.fetchone()[0]
            future = self._vectors.submit(copy_context().run, run)
        except BaseException:
            self._vector_slots.release()
            raise
        future.add_done_callback(lambda _: self._vector_slots.release())
        return future

    @contextmanager
    def _evidence_cursor(self, existing=None) -> Iterator:
        """A dictionary cursor on the store schema for evidence_reads."""

        with (
            (
                nullcontext(existing) if existing is not None else self.db.transaction(budget(240))
            ) as cur,
            add_cursor(cur, self.db.schema) as evidence,
        ):
            yield evidence

    def _fill_submitters(self, entries: Iterable[AnyEntry], cursor=None) -> None:
        """Resolve the submitter of each evidence source from its message and Add task."""
        missing = []
        for entry in entries:
            sources = list(entry.extra.sources)
            if isinstance(entry, Decision):
                for child in (*entry.history, *entry.conflicts):
                    sources.extend(child.member_sources)
                for child in entry.history:
                    if child.change_source:
                        sources.append(child.change_source)
                    for conflict in child.conflicts:
                        sources.extend(conflict.member_sources)
            missing.extend(
                (entry.space_id, source)
                for source in sources
                if not source.user_ids
                and source.message_id
                and (source.episode_id or source.conversation_id)
            )
        if not missing:
            return
        with self._evidence_cursor(cursor) as cur:
            execute_lookup(
                cur,
                sql.EVIDENCE_SUBMITTERS,
                (
                    [sid for sid, _ in missing],
                    [s.episode_id for _, s in missing],
                    [s.conversation_id for _, s in missing],
                    [s.message_id for _, s in missing],
                ),
                "submitters",
            )
            for row in cur:
                task = task_at(row["ranges"] or {}, row["message_seq"]) or row["task_id"]
                owner = (row["owners"] or {}).get(task) or {}
                missing[row["pos"] - 1][1].user_ids = as_list(
                    owner.get("member_ids") or owner.get("user_id") or row["sole_submitter"]
                )

    def validate_vector(self, vector: Vector) -> None:
        """Reject invalid provider results once before fanning out to vector indexes."""
        if (
            isinstance(self.db, PostgresProjectDB)
            and len(vector.values) != self.db.config.embedding_dimension
        ):
            raise ValueError("Query embedding dimension does not match the index")
        vector.sql_value()

    def validate(self, scope: Scope, *, check_empty: bool = True) -> Scope:
        if not scope.spaces:
            raise MissingSpaceError
        empty = False
        try:
            if check_empty and isinstance(self.db, PostgresProjectDB):
                projects, empty = self.db.search_spaces(list(scope.spaces))
            else:
                spaces = self.db.assert_spaces(list(scope.spaces))
                projects = {space.project_id for space in spaces}
        except SpaceNotFoundError as exc:
            raise MissingSpaceError from exc
        project_id = next(iter(projects)) if len(projects) == 1 else None
        return Scope(project_id, scope.spaces, empty)

    def recall(
        self,
        scope: Scope,
        query: str,
        vector: _QueryVector,
        session: str | None,
        limit: int,
        threshold: float = 0.45,
        filters: list[TopicFilter] | None = None,
    ) -> tuple[list[Hit], bool]:
        params = {
            "spaces": list(scope.spaces or ()),
            "k": max(10, limit * 2),
            "entry_candidates": max(60, limit * 12),
            "limit": limit,
            "threshold": threshold,
            "unfiled_decision_limit": limit,
            "filters": filters,
            "query": query,
            "session": session,
            "entry_types": sorted(ENTRY_FIELDS),
        }
        with self.db.transaction(budget(240)) as cur:
            reads = _SerialReads(self.db, cur, vector)
            sibling = self._start_vectors(reads, params)
            # The exporting transaction must still fetch details after both sets of keys arrive.
            detail_reads = int(reads.batch is not None)
            try:
                topics = reads.read(
                    lambda c: _ranked(self.db, c, "topic", params),
                    240,
                    following=1 + detail_reads + self._serial_vector_count(reads.state, sibling),
                )
                lexical = reads.read(
                    lambda c: _entry_candidates(self.db, c, params),
                    240,
                    following=detail_reads + self._serial_vector_count(reads.state, sibling),
                )
                vectors = None
                if sibling is not None:
                    try:
                        vectors = sibling.result(
                            timeout=reads.available(
                                monotonic(), detail_reads if lexical and lexical.rows else 0
                            )
                        )
                    except (FutureTimeoutError, TimeoutError):
                        vectors = (None, None)
                semantic_topics, semantic = vectors or self._vector_group(reads, params)
            finally:
                if sibling is not None:
                    sibling.cancel()
            if reads.batch is not None:
                lexical, semantic = _load_entry_lanes(reads, lexical, semantic)
                reads.batch.finish()
            partial = reads.check_results((topics, lexical), (semantic_topics, semantic))
            text = lexical.merged(params, semantic=False) if lexical else []
            vec = semantic.merged(params, semantic=True) if semantic else []
            partial |= any(lane.partial for lane in (lexical, semantic) if lane is not None)
            selection = self._topics(
                cur,
                params,
                threshold,
                topics or [],
                semantic_topics or [],
                text,
                vec,
                reads.state.ranking,
            )
        return selection.render(params, threshold, reads.state.ranking), partial

    def _diversify(self, cur, groups, spaces):
        # Bound the pairwise work across the entire request. Only read IDs
        # already authorized and above threshold, within their own Space.
        ids = list(dict.fromkeys(row["id"] for rows, _ in groups for _, _, row in rows))
        if not ids or len(ids) > 64:
            return
        grouped = len(groups) > 1
        params = (spaces, ids)
        if grouped:
            buckets = []
            members = []
            for i, (rows, _) in enumerate(groups):
                for _, _, row in rows:
                    buckets.append(i)
                    members.append(row["id"])
            params += (buckets, members)
        try:
            with self.db.savepoint(cur, budget(25)), self._evidence_cursor(cur) as evidence:
                execute_search(
                    evidence,
                    "entry_similarities",
                    sql.entry_similarities(grouped=grouped),
                    params,
                )
                similarities = {
                    tuple(sorted((pair["lhs"], pair["rhs"]))): pair["cosine"]
                    for pair in evidence
                    if 0.7 < pair["cosine"] <= 1
                }
        except QueryAbortedError:
            return
        for rows, limit in groups:
            rows[:] = _diverse_entries(rows, limit, similarities)

    def _topics(
        self, cur, params, threshold, topics, topic_vectors, text, vec, trace
    ) -> _TopicSelection:
        # Topics and their entries compete for the same root slots. Calibrate
        # both against the same pool even if only one has semantic matches.
        project_peak = max(
            (1 - row["measure"] for lane in (topic_vectors, vec) for row in lane), default=-1.0
        )
        roots = {
            r["id"]: (score, rank, r)
            for score, rank, r in _rank_topics(
                topics, topic_vectors, threshold, trace, project_peak
            )
        }
        entries = defaultdict(list)
        ranked = _rank_topics(text, vec, threshold, trace, project_peak)
        unfiled = []
        for score, rank, row in ranked:
            if not row["topic_ids"] and row.get("group_id") is None:
                unfiled.append((score, rank, row))
                continue
            for topic_id in row["topic_ids"]:
                entries[topic_id].append((score, rank, row))

        priority = _topic_priority(roots, entries)
        candidates = set(entries) | roots.keys()
        ids = [tid for tid in sorted(candidates, key=priority) if -priority(tid)[0] >= threshold]
        if trace is not None:
            root_ranks = {tid: rank for rank, tid in enumerate(ids, 1)}
        limit = params["limit"]
        cutoff = -priority(ids[limit - 1])[0] if 0 < limit <= len(ids) else 0
        preferred, parent = _protect_decision(ids, ranked, params, cutoff)
        ids = ids[: params["k"]]
        if trace is not None:
            _trace_shortlist(trace, root_ranks, ids, preferred, limit, threshold)
        topics = {tid: roots[tid][2]["topic"] for tid in ids if tid in roots}
        topics.update(
            {
                t.id: t
                for t in self.db.get_topics_detail(
                    cur, [tid for tid in ids if tid not in topics], False
                )
            }
        )
        limit = params["unfiled_decision_limit"]
        if limit:
            groups = [(entries[tid], _ENTRY_TOPIC_LIMIT) for tid in ids]
            groups.append((unfiled, limit - len(ids)))
            competing = []
            for rows, slots in groups:
                if 0 < slots < len(rows) and rows[slots][0] >= threshold:
                    rows[:] = [r for r in rows if r[0] >= threshold]
                    if any(r[2]["kind"] == "decision" for r in rows):
                        competing.append((rows, slots))
            if competing:
                self._diversify(cur, competing, params["spaces"])
        for tid in ids:
            _reserve_decision(
                entries[tid], _ENTRY_TOPIC_LIMIT, threshold, preferred if tid == parent else None
            )
        if preferred and parent is None:
            _reserve_decision(unfiled, 1, threshold, preferred)
        else:
            _reserve_decision(unfiled, params["limit"] - len(ids), threshold)
        self._fill_submitters(
            (
                row["entry"]
                for tid in ids
                for strength, _, row in entries[tid][:_ENTRY_TOPIC_LIMIT]
                if strength >= threshold
            ),
            cur,
        )
        return _TopicSelection(ids, roots, topics, entries, unfiled, preferred, parent)

    def search_episodes(
        self,
        scope: Scope,
        query: str,
        vector: _QueryVector,
        limit: int,
        threshold: float,
        filters: list[TopicFilter] | None = None,
    ) -> list[dict]:
        spaces = list(scope.spaces or ())
        with self.db.transaction(budget(_EPISODE_QUERY_MS)) as cur:
            reads = _SerialReads(self.db, cur, vector)
            lexical = reads.read(
                lambda c: self.db.search_episodes_by_fulltext(
                    c, spaces, query, limit, filters=filters
                ),
                _EPISODE_QUERY_MS,
                following=int(reads.state.vector is not None),
            )
            if lexical is not None:
                reads.state.fallback = lambda: _rank_episodes(
                    lexical, [], limit, threshold, reads.state
                )
            semantic = reads.read(
                lambda c, v: self.db.search_episodes_by_embedding(
                    c, spaces, v, limit, filters=filters
                ),
                _EPISODE_QUERY_MS,
                semantic=True,
            )
            reads.check_results((lexical,), (semantic,))
        return _rank_episodes(lexical, semantic, limit, threshold, reads.state)

    def search_messages(
        self,
        scope: Scope,
        query: str,
        vector: _QueryVector,
        limit: int,
        threshold: float,
        filters: list[TopicFilter] | None = None,
    ) -> list[dict]:
        spaces = list(scope.spaces or ())
        top_k = max(20, limit * 3)
        # Extract before checkout. Policy selection and final ranking need the full query.
        keywords = message_fulltext_query(query)
        rank_terms = message_rank_terms(keywords)
        focus = message_fulltext_query(_policy_focus(query))
        if focus == keywords:
            focus = ""
        with self.db.transaction(budget(240)) as cur:
            reads = _SerialReads(self.db, cur, vector)

            def fulltext(text: str, timeout_ms: int, following: int) -> list | None:
                return reads.read(
                    lambda c: self.db.search_message_rows_by_fulltext(
                        c, spaces, text, top_k=top_k, filters=filters
                    ),
                    timeout_ms,
                    following=following,
                )

            vectors = 2 if reads.state.vector is not None else 0
            text = [fulltext(keywords, 240, vectors + bool(focus))]
            if focus:
                text.append(fulltext(focus, 45, vectors))
            lexical = [hit for result in text if result is not None for hit in result]

            def rank(semantic, turns=()):
                return _rank_messages(
                    lexical,
                    semantic,
                    limit,
                    threshold,
                    query,
                    reads.state,
                    turns,
                    keywords=rank_terms,
                )

            if any(result is not None for result in text):
                reads.state.fallback = lambda: rank([])
            rows = reads.read(
                lambda c, v: self.db.search_message_rows_by_embedding(
                    c, spaces, v, top_k=top_k, filters=filters
                ),
                _MESSAGE_VECTOR_MS,
                semantic=True,
                following=1,
            )
            if rows is not None:
                reads.state.fallback = lambda: rank(rows)
            turn_rows = reads.read(
                lambda c, v: self.db.search_turns_by_embedding(
                    c, spaces, v, top_k=limit, filters=filters
                ),
                _TURN_VECTOR_MS,
                semantic=True,
            )
            reads.check_results(tuple(text), (rows, turn_rows))
        return rank(rows, turn_rows)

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
        with self._evidence_cursor() as cur:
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
        with self._evidence_cursor() as cur:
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

    @contextmanager
    def _lookup_cursor(self) -> Iterator:
        # Hold one snapshot through source resolution, then release it before rendering.
        with self.db.transaction() as cur:
            lookup_stage("main")
            yield cur
            lookup_stage("release")
        lookup_stage("assemble")

    @db_context("get_memory_by_id")
    def get(
        self, scope: Scope, memory_id: str, time_filter: TopicFilter | None = None
    ) -> dict | None:
        if memory_id.startswith("topic_"):
            with self._lookup_cursor() as cur:
                topics = self.db.get_topics_detail(cur, [memory_id])
                if not topics or not _in_scope(scope, topics[0]):
                    return None
                topic = topics[0]
                if time_filter and not time_filter.matches(topic.create_time, topic.update_time):
                    return None
                lookup_stage("submitters")
                self._fill_submitters(_entries(topic), cur)
            snap = _snapshot(topic)
            header = _header(snap)
            return {**topic_detail(header, topic.space_id, _items(snap), True), "kind": "topic"}
        with self._lookup_cursor() as cur:
            entry = self.db.get_entry(memory_id, cur=cur)
            if entry is None:
                episodes = self.db.find_episode(memory_id, scope.params()["spaces"], cur=cur)
            else:
                if time_filter and not time_filter.matches(entry.create_time, entry.update_time):
                    return None
                if not _in_scope(scope, entry):
                    return None
                # Staged entries have no Topic. A dangling Topic ID still fails closed.
                context = {"space_id": entry.space_id, "topic_ids": []}
                if isinstance(entry, Decision) and entry.status == EntryStatus.CONFLICT:
                    context.update(status="conflict", parent_decision_id=entry.parent_decision_id)
                if entry.topic_ids:
                    topics = self.db.get_topics_detail(
                        cur, list(entry.topic_ids), with_entries=False
                    )
                    if not topics or topics[0].space_id != entry.space_id:
                        return None
                    context.update(topic_ids=[topics[0].id], topic_name=topics[0].topic_name)
                lookup_stage("submitters")
                self._fill_submitters([entry], cur)
        if entry is None:
            if not episodes:
                return None
            episode = episodes[0]
            created = episode.create_time or episode.first_chat_time
            updated = max(created, episode.last_chat_time)
            if time_filter and not time_filter.matches(created, updated):
                return None
            return {
                **_episode_view(episode),
                "kind": "episode",
                "item_type": "episode",
                "update_time": updated.isoformat(),
                "episode_text": episode.content,
            }
        kind = entry.entry_type
        item = entry_snapshot(kind, _entry_payload(entry))
        if item is None:
            return None
        return {
            **entry_view(kind, item.model_dump(exclude_none=True), True),
            **context,
            "kind": kind,
        }

    def list_topics(self, scope: Scope, page: int, size: int, filters: dict) -> dict:
        scope = self.validate(scope, check_empty=False)
        groups = [parse_time_filter(filters)] if filters else None
        (space,) = scope.spaces
        listed = self.db.list_topics(space, groups, page, size, preview_size=5, published_only=True)
        self._fill_submitters(e for t in listed.items for e in _entries(t))
        return {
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
        self, scope: Scope, topic: str, kind: str, page: int, size: int, filters: dict | None = None
    ) -> dict | None:
        groups = [parse_time_filter(filters)] if filters else None
        topics = self.db.get_topics_detail(None, [topic], with_entries=False)
        if not topics or not _in_scope(scope, topics[0]):
            return None
        listed = self.db.list_entries(topic, kind, filters=groups, page=page, size=size)
        items = []
        if listed.items:
            self._fill_submitters(listed.items)
            snap = _snapshot(topics[0], listed.items)
            by_id = {item["id"]: entry_view(kind, item, True) for item in snap[ENTRY_FIELDS[kind]]}
            items = [by_id[entry.id] for entry in listed.items]
        return {"total": listed.total, "entry_detail_list": items}
