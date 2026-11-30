"""Scoped reads from the same PostgreSQL rows that Add commits."""

from collections import defaultdict
from dataclasses import dataclass

from memos.project_dbs.base import BaseProjectDB
from memos.project_dbs.exceptions import (
    AmbiguousConversationError,
    DomainNotFoundError,
    QueryAbortedError,
    SpaceNotFoundError,
)
from memos.project_dbs.item import TimeRange, TopicFilter
from memos.project_memory.add_layout import entry_item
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


def _ranked(db: BaseProjectDB, cur, kind, params, *, semantic=False):
    """The ranked rows of one lane: the storage search of `kind` (full text, or vector with
    semantic), as rows with the fields the ranking reads; measure is the distance for vectors."""
    spaces, domains, k = params["spaces"], params["domains"], params["k"]
    query = params["vector"] if semantic else params["query"]
    if kind == "topic":
        search = db.search_topics_by_embedding if semantic else db.search_topics_by_fulltext
        hits = search(cur, spaces, query, domains, top_k=k, conversation_id=params["session"])
        return [_topic_row(hit, semantic) for hit in hits]
    if kind == "entry":
        search = db.search_entries_by_embedding if semantic else db.search_entries_by_fulltext
        hits = search(
            cur, spaces, query, params["ids"], domains, per_topic=k,
            conversation_id=params["session"],
        )  # fmt: skip
        return [
            _entry_row(hit, semantic, params["current_by_topic"][hit.entry.topic_id])
            for hit in hits
        ]
    if kind == "episode":
        search = db.search_episodes_by_embedding if semantic else db.search_episodes_by_fulltext
        hits = search(cur, spaces, query, domains, top_k=k)
        return [
            {**_episode_row(hit.episode), "measure": 1 - hit.score if semantic else hit.score}
            for hit in hits
        ]
    if kind == "message":  # full text only
        hits = db.search_messages_by_fulltext(cur, spaces, query, domains, top_k=k)
        return [{**_message_row(hit), "measure": hit.score} for hit in hits]
    if kind == "turn":  # vector only
        hits = db.search_turns_by_embedding(cur, spaces, query, domains, top_k=k)
        return [{**_turn_row(hit), "measure": 1 - hit.score} for hit in hits]
    raise ValueError(f"Unknown recall lane {kind}")


def _search_rows(db: BaseProjectDB, cur, kind, params, *, lexical=True):
    text = _ranked(db, cur, kind, params) if lexical else []
    if params["vector"] is None:
        return text, [], True
    try:
        # The vector lane has its own time budget; a failure keeps the text rows.
        with db.savepoint(cur, budget(75)):
            semantic = _ranked(db, cur, kind, params, semantic=True)
    except QueryAbortedError:
        return text, [], True
    return text, [r for r in semantic if 1 - r["measure"] >= 0.35], False


def _topic_row(hit, semantic):
    """A topic hit as the row ranking reads: measure is the distance for vectors."""
    return {
        "id": hit.topic.id,
        "space_id": hit.topic.space_id,
        "kind": "topic",
        "current": hit.in_conversation,
        "measure": 1 - hit.score if semantic else hit.score,
        "topic": hit.topic,
    }


def _entry_row(hit, semantic, current):
    entry = hit.entry
    return {
        "id": entry.id,
        "space_id": entry.space_id,
        "topic_id": entry.topic_id,
        "kind": entry.entry_type,
        "current": current,
        "measure": 1 - hit.score if semantic else hit.score,
        "entry": entry,
    }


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
    def __init__(self, db: BaseProjectDB):
        self.db = db

    def validate(self, scope: Scope) -> Scope:
        if not scope.spaces:
            raise MissingSpaceError
        # Spaces are not checked to share one project: the cloud gateway owns that check, and
        # a scope across projects is unsupported (messages of the same conversation and id in
        # two projects would merge in the trajectory lane).
        try:
            self.db.assert_spaces(list(scope.spaces), list(scope.domains))
        except SpaceNotFoundError as exc:
            raise MissingSpaceError from exc
        except DomainNotFoundError as exc:
            raise UnknownDomainError from exc
        return scope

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
            "spaces": None if scope.spaces is None else list(scope.spaces),
            "domains": list(scope.domains),
            "k": max(10, limit * 2),
            "query": query,
            "session": session,
            "vector": vector.values if vector else None,
        }
        with self.db.transaction(budget(240)) as cur:
            if channel == "project":
                return self._topics(cur, params, session, threshold)
            if channel == "episode":
                return self._episodes(cur, params, session)
            if channel == "trajectory":
                return self._trajectory(cur, params, session)
            raise ValueError("Unknown project recall channel")

    def _topics(self, cur, params, session, threshold):
        text, vec, partial = _search_rows(self.db, cur, "topic", params)
        roots = _rank_topics(text, vec, session)
        ids = [r["id"] for _, _, r in roots][: params["k"]]
        entries = defaultdict(list)
        if ids:
            current_by_topic = {r["id"]: r["current"] for _, _, r in roots}
            text, vec, missing = _search_rows(
                self.db, cur, "entry", {**params, "ids": ids, "current_by_topic": current_by_topic}
            )
            partial |= missing
            for score, rank, row in _rank_topics(text, vec, session):
                entries[row["topic_id"]].append((score, rank, row))
        hits = []
        for root_score, root_rank, root in roots[: len(ids)]:
            sid, tid = root["space_id"], root["id"]
            # The hits carry their topic and entries: the snapshot needs no further read.
            matched = {row["id"]: row["entry"] for _, _, row in entries[tid]}
            snap = _snapshot(root["topic"], list(matched.values()))
            header = _header(snap)
            current = root["current"]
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
        text, vec, partial = _search_rows(self.db, cur, "episode", params)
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
        text = _ranked(self.db, cur, "message", params)
        _, turns, partial = _search_rows(self.db, cur, "turn", params, lexical=False)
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
            found = self.db.get_messages_by_ids(
                cur, params["spaces"], params["domains"], [(best_turn[k][1], k[1]) for k in missing]
            )
            rows.update({(r["conversation_id"], r["id"]): r for r in map(_message_row, found)})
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
        # related_id is still validated but does not filter for now.
        _, bounds = parse_topic_filters(filters)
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
            {k: v for k, v in row.model_dump(exclude={"message_seq"}).items() if v is not None}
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
