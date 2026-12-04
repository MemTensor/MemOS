"""Scoped reads from the same PostgreSQL rows that Add commits."""

import re

from collections import defaultdict
from collections.abc import Iterable, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING

from memos.project_dbs.base import BaseProjectDB
from memos.project_dbs.exceptions import (
    DomainNotFoundError,
    QueryAbortedError,
    SpaceNotFoundError,
)
from memos.project_dbs.item import AnyEntry, Decision, EntrySource, Experience, Timeline
from memos.project_memory import evidence_reads
from memos.project_memory.add_evidence import text_at
from memos.project_memory.add_layout import entry_item
from memos.project_memory.add_store import task_at
from memos.project_memory.index import Vector, terms
from memos.project_memory.topic_projection import topic_snapshot
from memos.project_memory.types import as_list
from memos.project_memory.views import (
    ENTRY_FIELDS,
    budget,
    entry_view,
    parse_time_filter,
    topic_detail,
)


if TYPE_CHECKING:
    from memos.project_dbs.item import ChunkHit


_CHUNK_SOURCE_PATH = re.compile(
    r"/(?:content|tool_calls/[0-9]{1,8}/function/arguments|attachments/[0-9]{1,8}/text)"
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
    entries: tuple["Hit", ...] = ()

    @property
    def key(self) -> tuple:
        scope = self.bucket["cube_id"] if self.bucket is not None else self.data.get("space_id", "")
        return self.group, scope, self.data["id"]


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
    entry = hit.entry
    return {
        "id": entry.id,
        "space_id": entry.space_id,
        "topic_id": entry.topic_id,
        "kind": entry.entry_type,
        "current": False,  # the current-conversation boost is for topics only
        "measure": 1 - hit.score if semantic else hit.score,
        "entry": entry,
    }


def _ranked(db: BaseProjectDB, cur, kind, params, *, semantic=False):
    """The ranked rows of one lane: the storage search of `kind` (full text, or vector with
    semantic)."""
    spaces, domains, session = params["spaces"], params["domains"], params["session"]
    query = params["vector"] if semantic else params["query"]
    if kind == "topic":
        search = db.search_topics_by_embedding if semantic else db.search_topics_by_fulltext
        hits = search(cur, spaces, query, domains, top_k=params["k"], conversation_id=session)
        return [_topic_row(hit, semantic) for hit in hits]
    if kind == "entry":
        search = db.search_entries_by_embedding if semantic else db.search_entries_by_fulltext
        hits = search(
            cur, spaces, query, domains=domains, top_k=params["entry_candidates"], per_topic=6,
            entry_types=params["entry_types"], conversation_id=session,
        )  # fmt: skip
        return [_entry_row(hit, semantic) for hit in hits]
    raise ValueError(f"Unknown recall lane {kind}")


def _search_rows(db: BaseProjectDB, cur, kind, params):
    text = _ranked(db, cur, kind, params)
    if params["vector"] is None:
        return text, [], True
    try:
        # The vector lane has its own time budget; a failure keeps the text rows.
        with db.savepoint(cur, budget(75)):
            semantic = _ranked(db, cur, kind, params, semantic=True)
    except QueryAbortedError:
        return text, [], True
    return text, [r for r in semantic if 1 - r["measure"] >= 0.35], False


def _rank_topics(lexical, semantic, session):
    """The strongest matching row determines relevance; use reciprocal ranks to break ties."""
    scores = {}
    for rows, is_vector in ((lexical, False), (semantic, True)):
        seen = set()
        for rank, row in enumerate(rows, 1):
            key = row["id"]
            score = 1 - row["measure"] if is_vector else row["measure"] / (row["measure"] + 0.1)
            if row["current"] and row["kind"] == "topic":
                score = min(1, score + 0.1)
            strength, rrf, _ = scores.get(key, (0, 0, row))
            scores[key] = max(strength, score), rrf + (0 if key in seen else 1 / (60 + rank)), row
            seen.add(key)
    return sorted(scores.values(), key=lambda item: (-item[0], -item[1], item[2]["id"]))


def _entries(topic):
    return [*topic.decisions, *topic.experiences, *topic.timeline]


def _snapshot(topic, entries=None):
    """The topic_snapshot of a project_dbs Topic: its header with the conversation times as
    create_time / update_time, the entries (default: the Topic's own) as Add dicts."""
    row = {
        "id": topic.id,
        "domain": topic.domain,
        "topic_name": topic.topic_name,
        "topic_summary": topic.topic_summary,
        "topic_description": topic.topic_description,
        "create_time": topic.first_chat_time,
        "update_time": topic.last_chat_time,
        "sources": [source.model_dump(mode="json", exclude_unset=True) for source in topic.sources],
        **{field: [] for field in ENTRY_FIELDS.values()},
    }
    for entry in _entries(topic) if entries is None else entries:
        item = entry_item(entry)
        if entry.entry_type == "experience":
            item.update(content=entry.content, version=entry.version)
        row[ENTRY_FIELDS[entry.entry_type]].append(item)
    return topic_snapshot(row).model_dump(exclude_none=True)


def _in_scope(scope, topic):
    """Whether a topic read by id lies in the scope (spaces, domain names)."""
    return (
        (scope.spaces is None or topic.space_id in scope.spaces)
        and not scope.domains
        and scope.domain_ids is None
    )


def _header(snapshot):
    return {k: v for k, v in snapshot.items() if k != "domain" and k not in ENTRY_FIELDS.values()}


def _items(snapshot):
    return [(kind, item) for kind, field in ENTRY_FIELDS.items() for item in snapshot[field]]


def _component(header, item):
    return {
        **item,
        "topic_id": header["id"],
        "space_id": header["space_id"],
        "topic_name": header["topic_name"],
    }


def _search_source(evidence) -> dict:
    source = {"conversation_id": evidence.conversation_id, "user_ids": evidence.user_ids}
    if message_id := getattr(evidence, "message_id", None):
        source["message_id"] = message_id
    return source


def _search_statement(card) -> dict:
    return {
        "content": card.content,
        "create_time": card.create_time.isoformat(),
        "user_ids": card.user_ids,
    }


def _search_entry(entry, topic, score: float) -> dict:
    data = {
        **_search_statement(entry),
        "id": entry.id,
        "topic_id": topic.id,
        "space_id": topic.space_id,
        "relativity": score,
    }
    extra = entry.extra
    if isinstance(entry, Decision):
        if entry.history:
            data["history"] = [
                {
                    **_search_statement(card),
                    "reason": card.reason or None,
                    "sources": [_search_source(s) for s in card.sources],
                    "change_sources": [_search_source(s) for s in card.change_sources],
                }
                for card in entry.history
            ]
        if entry.conflicts:
            data["conflicts"] = [
                {**_search_statement(card), "sources": [_search_source(s) for s in card.sources]}
                for card in entry.conflicts
            ]
    elif isinstance(entry, Experience):
        # Keep the same lifecycle calculation as the detail view.
        view = entry_view("experience", entry_item(entry), False)
        data.update(
            task_intent=extra.card.task_intent,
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


def _chunk_messages(
    db: BaseProjectDB,
    cur,
    spaces: list[str],
    hits: list[tuple[float, "ChunkHit"]],
    query: str,
    limit: int,
) -> list[dict]:
    """Project each visible chunk back to exact fragments of its original messages."""
    pairs = list(
        dict.fromkeys(
            (hit.episode_id, ref.message_id) for _, hit in hits for ref in hit.chunk.source_refs
        )
    )
    originals = {
        (row.episode_id, row.message_id): (
            row.message_seq,
            row.model_dump(include={"content", "tool_calls", "attachments"}),
        )
        for row in db.get_messages_by_ids(cur, spaces, None, pairs)
    }
    query_terms = set(terms(query))
    result = {}
    for score, hit in hits:
        chunk = hit.chunk
        fragments = {}
        for ref in chunk.source_refs:
            key = (chunk.project_id, chunk.conversation_key, ref.message_id)
            original = originals.get((hit.episode_id, ref.message_id))
            if (
                original is None
                or original[0] is None
                or not chunk.message_seq_start <= original[0] <= chunk.message_seq_end
                or not _CHUNK_SOURCE_PATH.fullmatch(ref.source_path)
            ):
                break
            text = text_at(original[1], ref.source_path)
            if text is None or not 0 <= ref.start < ref.end <= len(text):
                break
            fragment = text[ref.start : ref.end]
            matches = len(query_terms.intersection(terms(fragment)))
            if key not in fragments or matches > fragments[key][0]:
                fragments[key] = (
                    matches,
                    {
                        "message_id": ref.message_id,
                        "conversation_id": chunk.conversation_key,
                        "content": fragment,
                        "relativity": min(1.0, max(0.0, score)),
                    },
                )
        else:
            for key, (_, fragment) in sorted(fragments.items(), key=lambda item: -item[1][0]):
                result.setdefault(key, fragment)
            if len(result) >= limit:
                break
    return list(result.values())[:limit]


class RetrievalStore:
    def __init__(self, db: BaseProjectDB):
        self.db = db

    @contextmanager
    def _evidence_cursor(self, existing=None) -> Iterator:
        """A dictionary cursor on the store schema for evidence_reads.
        TODO(add migration): evidence_reads still runs its own SQL on Add's coming layout."""
        from psycopg2 import sql
        from psycopg2.extras import RealDictCursor

        with (
            (
                nullcontext(existing) if existing is not None else self.db.transaction(budget(240))
            ) as cur,
            cur.connection.cursor(cursor_factory=RealDictCursor) as evidence,
        ):
            evidence.execute(
                sql.SQL("SET LOCAL search_path TO {}, public").format(
                    sql.Identifier(self.db.schema)
                )
            )
            yield evidence

    def _fill_submitters(self, entries: Iterable[AnyEntry], cursor=None) -> None:
        """Resolve legacy evidence against the original message and Add task in the same space."""
        missing = []
        for entry in entries:
            if isinstance(entry, Timeline) and not entry.extra.sources:
                extra = entry.extra
                ids = extra.message_ids or ([None] if extra.conversation_id else [])
                extra.sources = [
                    EntrySource(
                        conversation_id=extra.conversation_id,
                        episode_id=extra.episode_id,
                        message_id=mid,
                    )
                    for mid in ids
                ]
            sources = list(entry.extra.sources)
            if isinstance(entry, Decision):
                for child in (*entry.history, *entry.conflicts):
                    sources.extend(child.sources)
                for child in entry.history:
                    sources.extend(child.change_sources)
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
            cur.execute(
                """SELECT r.pos, m.message_seq, m.task_id, j.organize_result->'task_ranges' AS ranges,
                          j.organize_result->'task_owners' AS owners,
                          CASE WHEN cardinality(j.task_ids) = 1 THEN j.user_id END AS sole_submitter
                   FROM unnest(%s::text[], %s::text[], %s::text[], %s::text[]) WITH ORDINALITY
                        AS r(space_id, episode_id, conversation_id, message_id, pos)
                   JOIN episodes e ON e.space_id = r.space_id
                       AND (r.episode_id IS NULL OR r.episode_id = e.id)
                       AND (r.conversation_id IS NULL OR r.conversation_id = e.conversation_key)
                   JOIN add_jobs j ON j.episode_id = e.id
                   JOIN spaces s ON s.id = e.space_id
                   JOIN messages m ON m.project_id = s.project_id
                       AND m.conversation_key = e.conversation_key AND m.message_id = r.message_id
                       AND m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end""",
                (
                    [sid for sid, _ in missing],
                    [s.episode_id for _, s in missing],
                    [s.conversation_id for _, s in missing],
                    [s.message_id for _, s in missing],
                ),
            )
            for row in cur:
                task = task_at(row["ranges"] or {}, row["message_seq"]) or row["task_id"]
                owner = (row["owners"] or {}).get(task) or {}
                missing[row["pos"] - 1][1].user_ids = as_list(
                    owner.get("member_ids") or owner.get("user_id") or row["sole_submitter"]
                )

    def validate(self, scope: Scope) -> Scope:
        if not scope.spaces:
            raise MissingSpaceError
        if scope.domains or scope.domain_ids is not None:
            raise UnknownDomainError("Domain filters are no longer supported")
        try:
            spaces = self.db.assert_spaces(list(scope.spaces))
        except SpaceNotFoundError as exc:
            raise MissingSpaceError from exc
        except DomainNotFoundError as exc:
            raise UnknownDomainError from exc
        projects = {space.project_id for space in spaces}
        project_id = next(iter(projects)) if len(projects) == 1 else None
        return Scope(project_id, scope.spaces, scope.domains, scope.domain_ids)

    def recall(
        self,
        scope: Scope,
        query: str,
        vector: Vector | None,
        session: str | None,
        limit: int,
        threshold: float = 0.45,
    ) -> tuple[list[Hit], bool]:
        params = {
            "spaces": list(scope.spaces or ()),
            "domains": list(scope.domains),
            "k": max(10, limit * 2),
            "entry_candidates": max(60, limit * 12),
            "query": query,
            "session": session,
            "vector": vector.values if vector else None,
        }
        with self.db.transaction(budget(240)) as cur:
            return self._topics(cur, params, session, threshold)

    def _topics(self, cur, params, session, threshold):
        text, vec, partial = _search_rows(self.db, cur, "topic", params)
        roots = {r["id"]: (score, rank, r) for score, rank, r in _rank_topics(text, vec, session)}
        entries = defaultdict(list)
        text, vec, missing = _search_rows(
            self.db, cur, "entry", {**params, "entry_types": sorted(ENTRY_FIELDS)}
        )
        partial |= missing
        for score, rank, row in _rank_topics(text, vec, session):
            entries[row["topic_id"]].append((score, rank, row))

        def priority(tid):
            root = roots.get(tid, (0, 0, None))
            score, rank, _ = max([root, *entries[tid]], key=lambda hit: hit[:2])
            return -score, -rank, tid

        candidates = set(entries) | roots.keys()
        ids = [tid for tid in sorted(candidates, key=priority) if -priority(tid)[0] >= threshold][
            : params["k"]
        ]
        topics = {tid: roots[tid][2]["topic"] for tid in ids if tid in roots}
        topics.update(
            {
                t.id: t
                for t in self.db.get_topics_detail(
                    cur, [tid for tid in ids if tid not in topics], False
                )
            }
        )
        self._fill_submitters(
            (
                row["entry"]
                for tid in ids
                for strength, _, row in entries[tid][:6]
                if strength >= threshold
            ),
            cur,
        )
        hits = []
        for tid in ids:
            topic = topics[tid]
            score, rank, _ = priority(tid)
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
            related = tuple(
                Hit(row["kind"] + "s", _search_entry(row["entry"], topic, strength), entry_rank)
                for strength, entry_rank, row in entries[tid][:6]
                if strength >= threshold
            )
            current = tid in roots and roots[tid][2]["current"]
            hits.append(Hit("topics", data, -rank, current, entries=related))
        return hits, partial

    def search_messages(
        self, scope: Scope, query: str, vector: Vector | None, limit: int, threshold: float
    ) -> list[dict]:
        spaces = list(scope.spaces or ())
        top_k = max(10, limit * 2)
        with self.db.transaction(budget(240)) as cur:
            lexical = self.db.search_chunks_by_fulltext(cur, spaces, query, top_k)
            semantic = []
            if vector is not None:
                try:
                    with self.db.savepoint(cur, budget(75)):
                        semantic = self.db.search_chunks_by_embedding(
                            cur, spaces, vector.values, top_k
                        )
                except QueryAbortedError:
                    pass  # The text index also covers chunks without an embedding.
            ranked = {hit.chunk.id: (hit.score / (hit.score + 0.1), hit) for hit in lexical}
            for hit in semantic:
                current = ranked.get(hit.chunk.id)
                if current is None or hit.score > current[0]:
                    ranked[hit.chunk.id] = (hit.score, hit)
            hits = sorted(
                (item for item in ranked.values() if item[0] >= threshold),
                key=lambda item: -item[0],
            )
            evidence = _chunk_messages(self.db, cur, spaces, hits, query, limit)
        if evidence or vector is None:
            return evidence
        # Older installations can still expose only published evidence windows.
        with self._evidence_cursor() as cur:
            return evidence_reads.search_messages(cur, scope.params(), vector, limit, threshold)

    def search_windows(self, scope: Scope, vector: Vector, limit: int) -> list[dict] | None:
        with self._evidence_cursor() as cur:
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

    def get(
        self, scope: Scope, memory_id: str, kind: str | None = None, conversation: str | None = None
    ) -> dict | None:
        if kind == "window":
            with self._evidence_cursor() as cur:
                params = {**scope.params(), "id": memory_id}
                matches = evidence_reads.read_window(cur, params, memory_id, conversation)
            if len(matches) > 1:
                raise AmbiguousMemoryError
            return {**matches[0], "id": memory_id, "kind": "window"} if matches else None
        # Topic ids carry the topic_ prefix; any other id is an entry (a decision child-row id
        # reads as its decision).
        if memory_id.startswith("topic_"):
            topics = self.db.get_topics_detail(None, [memory_id])
            if not topics or not _in_scope(scope, topics[0]):
                return None
            topic = topics[0]
            self._fill_submitters(_entries(topic))
            snap = _snapshot(topic)
            header = {**_header(snap), "space_id": topic.space_id}
            return {**topic_detail(header, topic.space_id, _items(snap), True), "kind": "topic"}
        entry = self.db.get_entry(memory_id)
        if entry is None:
            return None
        topics = self.db.get_topics_detail(None, [entry.topic_id], with_entries=False)
        if not topics or not _in_scope(scope, topics[0]):
            return None
        self._fill_submitters([entry])
        snap = _snapshot(topics[0], [entry])
        header = {**_header(snap), "space_id": entry.space_id}
        result = next(((k, i) for k, i in _items(snap) if i["id"] == entry.id), None)
        if result is None:
            return None
        kind, item = result
        return {**_component(header, entry_view(kind, item, True)), "kind": kind}

    def list_topics(self, scope: Scope, page: int, size: int, filters: dict) -> dict:
        scope = self.validate(scope)
        groups = [parse_time_filter(filters)] if filters else None
        (space,) = scope.spaces
        listed = self.db.list_topics(space, groups, page, size, preview_size=5)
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
