"""Add's view of the shared project memory tables (`memos.project_dbs`, postgres_init.sql).

The organize algorithm keeps working with one in-memory Topic dict per Topic: `decisions`,
`experiences` and `timeline` lists of entry dicts plus the Add fields `committed_at`,
`last_commit_key`, `created_by_episode_id`, `embedding_model_id` and the `deliverable` Formation
named it after (kept in `topics.extra`).
This module is the adapter between that representation and the storage layer:

- read: topic and entry rows are assembled into the item models of `memos.project_dbs.item`
  (decision history / conflicts from their ARCHIVED / CONFLICT child rows) and converted to Add
  dicts. History and conflict items carry their child-row `id` and a `seq` label (1..n in
  chat-time order); the decision module shows conflicts as `c1..cn` and keeps the item, and so
  its `id`, through its changes;
- write: the committed base snapshot is diffed against the proposed snapshot and turned into a
  `TopicCreate` / `TopicUpdate` (only new or changed entries are upserted) for
  `postgres_writer.write_change_set`, which runs in the caller's transaction. Rows Add creates
  get their ids from storage; ids the algorithm gave new entries and Topics are placeholders.

Topic times: `first_chat_time` / `last_chat_time` are the conversation times the algorithm
works with; `create_time` / `update_time` are read only (modification times written by
storage, used by the public read projection).

Field mapping (spec item.py): entry `time` <-> `chat_time`; decision evidence is stored in
`extra.sources`; experience evidence `content` / `segment_id` <-> `quote` / `episode_id`; a
retired experience (confidence below the floor) is stored ARCHIVED with its confidence clamped
to the model's range. Keys the models do not declare stay in `extra` (JsonPart keeps them);
Add's own entry counter (`version` in the dicts) is `extra.item_version`, while `row_version` is
the row's `version` column as read: an entry-lane commit checks experience and decision rows
against it.
"""

from __future__ import annotations

import json

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from memos.project_dbs import sql
from memos.project_dbs.evidence import source_records, source_user_ids
from memos.project_dbs.item import (
    ConflictCard,
    Decision,
    DecisionCard,
    EntrySource,
    EntryStatus,
    Experience,
    ExperienceCard,
    ExperienceSource,
    JsonPart,
    Source,
    Timeline,
    TopicCreate,
    TopicUpdate,
    normalize_experience_fields,
)
from memos.project_dbs.postgres_rows import TOPIC_FIELDS, entries_from_rows
from memos.project_dbs.postgres_writer import experience_content, tuple_cursor

from .add_entry_fields import experience_retired, experience_status
from .add_evidence import anchor_keys
from .experience import CONF_MAX, CONF_MIN
from .types import as_list, time_key


if TYPE_CHECKING:
    from collections.abc import Sequence


ENTRY_FIELDS = tuple(TOPIC_FIELDS.items())
TOPIC_EXTRA_FIELDS = (
    "committed_at",
    "last_commit_key",
    "created_by_episode_id",
    "embedding_model_id",
    "deliverable",
)
ITEM_VERSION = "item_version"


# ---------- values ----------
def _iso(value: Any) -> Any:
    return value.isoformat() if isinstance(value, datetime) else value


def aware_time(value: Any, fallback: datetime | None = None) -> datetime | None:
    """A timezone-aware datetime; naive values are UTC, unparsable ones give the fallback."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, str) and value:
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return fallback
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    return fallback


def vector_values(value: Any) -> list[float] | None:
    """A pgvector literal ("[0.1,0.2]") or a sequence as floats; None stays None."""
    if value is None:
        return None
    if isinstance(value, str):
        value = json.loads(value)
    return [float(part) for part in value]


def current_schema(cursor: Any) -> str:
    """The Add schema on the transaction's search path."""
    cursor.execute(sql.CURRENT_SCHEMA)
    row = cursor.fetchone()
    return next(iter(row.values())) if isinstance(row, dict) else row[0]


# ---------- read: models -> Add dicts ----------
def _conflict_items(cards: list[ConflictCard]) -> list[dict]:
    return [
        {
            "id": card.id,
            "seq": seq,
            "content": card.content,
            "time": _iso(card.chat_time),
            "user_ids": list(card.user_ids),
            "source": _card_source(card.source),
        }
        for seq, card in enumerate(cards, 1)
    ]


def _decision_item(entry: Decision) -> dict:
    extra = entry.extra.model_dump(mode="json")
    sources = extra.pop("sources", [])
    labels = extra.pop("user_labels", {})
    version = extra.pop(ITEM_VERSION, None) or 1
    return {
        **extra,
        "id": entry.id,
        "content": entry.content,
        "time": _iso(entry.chat_time),
        "user_ids": list(entry.user_ids),
        "source": sources[0] if sources else None,
        "sources": sources,
        "user_labels": labels,
        "version": version,
        "row_version": entry.version,
        "history": [
            {
                "id": card.id,
                "seq": seq,
                "content": card.content,
                "time": _iso(card.chat_time),
                "user_ids": list(card.user_ids),
                "reason": card.reason or "",
                "source": _card_source(card.source),
                **(
                    {"sources": [_card_source(s) for s in card.member_sources]}
                    if card.confirmations
                    else {}
                ),
                "change_source": _card_source(card.change_source),
                **({"conflicts": _conflict_items(card.conflicts)} if card.conflicts else {}),
            }
            for seq, card in enumerate(entry.history, 1)
        ],
        "conflicts": _conflict_items(entry.conflicts),
    }


def _experience_evidence(source: dict) -> dict:
    """An evidence item in Add's shape: the quote is `content`, the Episode is `segment_id`."""
    item = dict(source)
    item["content"] = item.pop("quote", None) or ""
    item["segment_id"] = item.pop("episode_id", None)
    return item


def _experience_item(entry: Experience) -> dict:
    extra = entry.extra.model_dump(mode="json")
    version = extra.pop(ITEM_VERSION, None) or 1
    item = {
        **extra,
        "id": entry.id,
        "time": _iso(entry.chat_time),
        "user_ids": list(entry.user_ids),
        "sources": [_experience_evidence(s) for s in extra.get("sources") or []],
        "version": version,
        "row_version": entry.version,
        "topic_ids": list(entry.topic_ids),
    }
    if entry.status == EntryStatus.ARCHIVED:
        item["archived"] = True
    return item


def _timeline_item(entry: Timeline) -> dict:
    return {
        **entry.extra.model_dump(mode="json"),
        "id": entry.id,
        "content": entry.content,
        "time": _iso(entry.chat_time),
        "user_ids": list(entry.user_ids),
        "row_version": entry.version,
    }


def entry_item(entry: Any) -> dict:
    """The Add dict of one entry model."""
    if entry.entry_type == "decision":
        return _decision_item(entry)
    if entry.entry_type == "experience":
        return _experience_item(entry)
    return _timeline_item(entry)


def load_commit_topics(cursor: Any, space_id: str, topic_ids: Sequence[str]) -> list[dict]:
    """Read only the current fences and duplicate-detection inputs for an attached S4.

    The original full merge basis is still required for the business diff. Never
    use this projection to generate proposals or to replace a missing baseline.
    """
    cursor.execute(sql.COMMIT_TOPIC_HEADERS, (space_id, list(topic_ids)))
    topics = {}
    for row in cursor.fetchall():
        topics[row["id"]] = {
            **row,
            **{key: row["extra"].get(key) for key in TOPIC_EXTRA_FIELDS},
            **{field: [] for _, field in ENTRY_FIELDS},
        }
    if not topics:
        return []
    cursor.execute(
        sql.COMMIT_ENTRY_CHECKS, (list(topics), int(EntryStatus.ACTIVE), int(EntryStatus.ARCHIVED))
    )
    for row in cursor.fetchall():
        kind = row["entry_type"]
        item = {"id": row["id"], "row_version": row["version"]}
        if kind == "decision":
            item["content"] = row["content"]
        elif kind == "experience":
            item["card"] = {"problem": row["problem"], "apply_steps": row["apply_steps"]}
            item["archived"] = row["status"] == EntryStatus.ARCHIVED
        for tid in row["topic_ids"]:
            if tid in topics:
                topics[tid][TOPIC_FIELDS[kind]].append(item)
                if row["projection_key"]:
                    topics[tid].setdefault("projection_keys", {})[row["id"]] = row["projection_key"]
    return list(topics.values())


def load_space_topics(
    cursor: Any, space_id: str, topic_ids: Sequence[str] | None = None
) -> list[dict[str, Any]]:
    if topic_ids is None:
        return load_topics(cursor, sql.SPACE_TOPICS, (space_id,))
    return load_topics(cursor, sql.SELECTED_TOPICS, (space_id, list(topic_ids)))


def load_topics(
    cursor: Any, where: str, params: tuple, *, entry_ids: list[str] | None = None
) -> list[dict[str, Any]]:
    """Topics matching `where` (over `topics t`, `spaces s`) as Add dicts.

    Entries are the ACTIVE rows plus retired (ARCHIVED) experiences in chat-time order;
    decisions carry their history and conflicts. Retrieval can restrict entries to matched IDs.
    Topics use the shared get/memory order (latest modification first)."""
    cursor.execute(sql.add_topics(where), params)
    topics = cursor.fetchall()
    if not topics:
        return []
    schema = current_schema(cursor)
    by_id: dict[str, dict[str, Any]] = {}
    for row in topics:
        extra = row["extra"] or {}
        anchors = row["anchors"] or []
        by_id[row["id"]] = {
            **row,
            "sources": row["sources"] or [],
            "anchors": anchors,
            # Add's recall keys (path:, symbol:, api:, anchor:), derived from the anchors.
            "anchor_keys": anchor_keys(anchors),
            **{key: extra.get(key) for key in TOPIC_EXTRA_FIELDS},
            **{field: [] for _, field in ENTRY_FIELDS},
        }
    if entry_ids == []:
        return list(by_id.values())
    with tuple_cursor(cursor) as cur:
        cur.execute(
            sql.add_entries(entry_ids is not None),
            (list(by_id), int(EntryStatus.ACTIVE), int(EntryStatus.ARCHIVED))
            + ((entry_ids,) if entry_ids is not None else ()),
        )
        rows = cur.fetchall()
        keys = {row[0]: row[-1] for row in rows if row[-1]}
        entries = entries_from_rows(
            cur, [row[:-1] for row in rows], with_children=True, schema=schema
        )
    for entry in entries:
        # Keep the actual read fence outside the business card. Only older projections
        # and manually edited bodies differ from the text generated by today's writer.
        mismatch = isinstance(entry, Experience) and entry.content != experience_content(
            entry.extra.card
        )
        for topic_id in entry.topic_ids:
            if topic_id in by_id:  # an entry of several Topics is read with each of them
                by_id[topic_id][TOPIC_FIELDS[entry.entry_type]].append(entry_item(entry))
                if mismatch:
                    by_id[topic_id].setdefault("stored_experience_text", {})[entry.id] = (
                        entry.content
                    )
                if entry.id in keys:
                    by_id[topic_id].setdefault("projection_keys", {})[entry.id] = keys[entry.id]
    return [by_id[row["id"]] for row in topics]


# ---------- write: Add dicts -> models ----------
_SOURCE_KEYS = ("conversation_id", "message_id", "episode_id", "quote")


def _entry_source(raw: Any) -> EntrySource | None:
    """A source with at least one known field; "" reads as missing."""
    if not isinstance(raw, dict):
        return None
    data = {key: value for key, value in raw.items() if key not in _SOURCE_KEYS}
    data.update({key: raw.get(key) or None for key in _SOURCE_KEYS})
    if not any(data[key] for key in _SOURCE_KEYS) and not source_user_ids(data):
        return None
    return EntrySource.model_validate(data)


def _entry_sources(record: dict, field: str = "sources") -> list[EntrySource]:
    return [s for raw in source_records(record, field) if (s := _entry_source(raw)) is not None]


def _card_source(source: EntrySource | None) -> dict | None:
    return source.model_dump(mode="json") if source is not None else None


def _first_source(record: dict, *fields: str) -> EntrySource | None:
    """The child row's single source: the reviewed shape, with the list fields accepted."""
    for field in fields:
        for raw in source_records(record, field):
            if (source := _entry_source(raw)) is not None:
                return source
    return None


def child_key(decision_id: str, kind: str, seq: int) -> str:
    """Key of a decision child row's vector in a changeset's `item_embeddings`."""
    return f"{decision_id}#{kind}{seq}"


def _vector(vectors: dict[str, Any], key: str) -> list[float] | None:
    return vector_values(vectors.get(key))


def _cards(
    item: dict, fallback: datetime, vectors: dict[str, Any], *, new: bool
) -> tuple[list[DecisionCard], list[ConflictCard]]:
    decision_id = item.get("id") or ""
    history = []
    for seq, raw in enumerate(item.get("history") or [], 1):
        card_id = None if new else raw.get("id")
        history.append(
            DecisionCard(
                id=card_id,
                content=raw.get("content") or "",
                chat_time=aware_time(raw.get("time"), fallback),
                user_ids=list(raw.get("user_ids") or []),
                reason=raw.get("reason") or None,
                source=_first_source(raw, "source", "sources"),
                change_source=_first_source(raw, "change_source", "change_sources"),
                # History is append-only: only a new child row takes a vector.
                embedding=None if card_id else _vector(vectors, child_key(decision_id, "h", seq)),
            )
        )
    conflicts = [
        ConflictCard(
            id=None if new else raw.get("id"),
            content=raw.get("content") or "",
            chat_time=aware_time(raw.get("time"), fallback),
            user_ids=list(raw.get("user_ids") or []),
            source=_first_source(raw, "source", "sources"),
            # Conflicts are rewritten wholesale, so every item takes its vector.
            embedding=_vector(vectors, child_key(decision_id, "c", raw.get("seq") or seq)),
        )
        for seq, raw in enumerate(item.get("conflicts") or [], 1)
    ]
    return history, conflicts


_DECISION_KEYS = {
    "id",
    "content",
    "time",
    "user_ids",
    "source",
    "sources",
    "user_labels",
    "history",
    "conflicts",
    "version",
    "row_version",
    "topic_ids",
    "space_id",
    "rev",
}


def _decision_model(item: dict, fallback: datetime, vectors: dict, *, new: bool) -> Decision:
    extra = {key: value for key, value in item.items() if key not in _DECISION_KEYS}
    sources = _entry_sources(item)
    if not sources and (source := _entry_source(item.get("source"))) is not None:
        sources = [source]
    extra.update(
        sources=sources,
        user_labels=dict(item.get("user_labels") or {}),
        **{ITEM_VERSION: item.get("version") or 1},
    )
    history, conflicts = _cards(item, fallback, vectors, new=new)
    return Decision(
        content=item.get("content") or "",
        chat_time=aware_time(item.get("time"), fallback),
        user_ids=list(item.get("user_ids") or []),
        extra=extra,
        history=history,
        conflicts=conflicts,
    )


_EXPERIENCE_KEYS = {
    "id",
    "card",
    "exp_status",
    "status",
    "confidence",
    "time",
    "user_ids",
    "sources",
    "archived",
    "version",
    "row_version",
    "content",
    "topic_ids",
    "space_id",
}
_SIGNALS = {"test", "build", "review", "user", "agent_note", "none"}
_ACTIONS = {"add", "confirm", "update", "refute"}
_CARD_TEXT = ("task", "problem", "apply_steps")
_EVIDENCE_MAPPED = {"content", "segment_id", *_SOURCE_KEYS, "chat_time", "signal", "action"}


def _evidence(raw: dict) -> ExperienceSource:
    data = {key: value for key, value in raw.items() if key not in _EVIDENCE_MAPPED}
    data.update(
        conversation_id=raw.get("conversation_id") or None,
        message_id=raw.get("message_id") or None,
        episode_id=raw.get("episode_id") or raw.get("segment_id") or None,
        quote=raw.get("quote") or raw.get("content") or None,
        chat_time=aware_time(raw.get("chat_time")),
        signal=raw.get("signal") if raw.get("signal") in _SIGNALS else None,
        action=raw.get("action") if raw.get("action") in _ACTIONS else None,
    )
    return ExperienceSource.model_validate(data)


def experience_card(item: dict) -> ExperienceCard:
    """Normalize an Add card identically before embedding and writing it."""
    # Resolve legacy names before filling missing text fields with empty strings.
    card = normalize_experience_fields(item.get("card") or {})
    card.update({key: str(card.get(key) or "") for key in _CARD_TEXT})
    card["anchors"] = [str(anchor) for anchor in card.get("anchors") or []]
    return ExperienceCard.model_validate(card)


def _experience_model(item: dict, fallback: datetime) -> Experience:
    confidence = item.get("confidence")
    confidence = 0.5 if confidence is None else float(confidence)
    status = experience_status(item)
    extra = {key: value for key, value in item.items() if key not in _EXPERIENCE_KEYS}
    if extra.get("last_supported_at") == "":
        extra["last_supported_at"] = None
    extra.update(
        card=experience_card(item),
        exp_status=status if status in ("verified", "candidate", "failed_attempt") else "candidate",
        confidence=min(CONF_MAX, max(CONF_MIN, confidence)),
        sources=[_evidence(raw) for raw in source_records(item)],
        **{ITEM_VERSION: item.get("version") or 1},
    )
    return Experience(
        # Retirement is the ARCHIVED status, not a confidence below the model's floor.
        status=EntryStatus.ARCHIVED if experience_retired(item) else EntryStatus.ACTIVE,
        content="",  # built from the card by the writer
        chat_time=aware_time(item.get("time"), fallback),
        user_ids=list(item.get("user_ids") or []),
        extra=extra,
    )


_TIMELINE_KEYS = {"id", "content", "time", "user_ids", "row_version", "topic_ids", "space_id"}


def _timeline_model(item: dict, fallback: datetime) -> Timeline:
    extra = {key: value for key, value in item.items() if key not in _TIMELINE_KEYS}
    users = list(item.get("user_ids") or [])
    refs = [ref.get("message_id") for ref in item.get("source_refs") or [] if isinstance(ref, dict)]
    extra.update(
        conversation_id=item.get("conversation_id") or None,
        message_ids=list(item.get("message_ids") or dict.fromkeys(r for r in refs if r)),
        episode_id=item.get("episode_id") or None,
        role_id=item.get("role_id") or (users[0] if users else None),
    )
    return Timeline(
        content=item.get("content") or "",
        chat_time=aware_time(item.get("time"), fallback),
        user_ids=users,
        extra=extra,
    )


def entry_model(
    kind: str,
    item: dict,
    fallback: datetime,
    vectors: dict[str, Any] | None = None,
    *,
    new: bool = False,
) -> Any:
    """The storage model of one Add entry dict; `new` drops every id (rows get storage ids).
    `vectors` maps entry ids (and `child_key`s) to the vectors prepared by add_index."""
    vectors = vectors or {}
    if kind == "decision":
        model = _decision_model(item, fallback, vectors, new=new)
    elif kind == "experience":
        model = _experience_model(item, fallback)
        model.topic_ids = list(item.get("topic_ids") or [])
    else:
        model = _timeline_model(item, fallback)
    if not new:
        model.id = item.get("id")
        model.version = int(item.get("row_version") or 1)
    model.embedding = _vector(vectors, item.get("id") or "")
    return model


def _comparable(model: Any) -> str:
    data = model.model_dump(
        mode="json", exclude={"version", "create_time", "update_time", "topic_ids", "space_id"}
    )
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def topic_sources(topic: dict) -> list[Source]:
    """`sources` items: {conversation_id, user_ids: [role ids], agent_id: first agent or None}."""
    sources = []
    for raw in topic.get("sources") or []:
        if not isinstance(raw, dict):
            continue
        agents = as_list(raw.get("agent_id"))
        data = {
            k: v
            for k, v in raw.items()
            if k not in ("conversation_id", "user_ids", "user_id", "agent_id")
        }
        data.update(
            conversation_id=raw.get("conversation_id") or None,
            user_ids=source_user_ids(raw),
            agent_id=agents[0] if agents else None,
        )
        sources.append(Source.model_validate(data))
    return sources


def topic_anchors(topic: dict) -> list[JsonPart]:
    """Anchors with a `key` (the first of Add's recall keys), so the storage-derived
    `anchor_keys` column indexes them."""
    anchors = []
    for raw in topic.get("anchors") or []:
        if isinstance(raw, dict):
            key = raw.get("key") or next(iter(anchor_keys([raw])), None)
            anchors.append(JsonPart.model_validate({**raw, "key": key}))
    return anchors


def _fallback_time(
    topic: dict, first: str = "first_chat_time", last: str = "last_chat_time"
) -> datetime:
    """The Topic's latest conversation time, for entries without a chat time."""
    return aware_time(topic.get(last)) or aware_time(topic.get(first)) or datetime.now(timezone.utc)


def topic_create(
    topic: dict,
    *,
    vectors: dict[str, Any] | None = None,
    embedding: list[float] | str | None = None,
) -> TopicCreate:
    """A new Topic from the proposed snapshot; every entry is new and gets a storage id."""
    fallback = _fallback_time(topic)
    return TopicCreate(
        topic_name=topic["topic_name"],
        topic_summary=topic.get("topic_summary") or "",
        topic_description=topic.get("topic_description") or "",
        entries=[
            entry_model(kind, item, fallback, vectors, new=True)
            for kind, field in ENTRY_FIELDS
            for item in topic.get(field) or []
        ],
        sources=topic_sources(topic),
        first_chat_time=aware_time(topic.get("first_chat_time"), fallback),
        last_chat_time=aware_time(topic.get("last_chat_time"), fallback),
        embedding=vector_values(embedding),
        anchors=topic_anchors(topic),
    )


def topic_update(
    base: dict,
    proposed: dict,
    *,
    vectors: dict[str, Any] | None = None,
    embedding: list[float] | str | None = None,
    keep_new_ids: bool = False,
) -> TopicUpdate:
    """The change from the committed `base` snapshot to `proposed`, guarded by its version:
    entries whose id storage does not hold are new, entries that differ are replaced by id,
    ACTIVE entries no longer proposed are deleted; sources are appended (storage merges them);
    header fields are sent only when they differ. Replaced entries carry the row version they
    were read at; `keep_new_ids` keeps the ids Add gave new entries (entry lanes insert them
    under those stable ids instead of generating new ones)."""
    fallback = _fallback_time(proposed)
    base_fallback = _fallback_time(base)
    upserts, keep = [], set()
    for kind, field in ENTRY_FIELDS:
        stored = {item["id"]: item for item in base.get(field) or [] if item.get("id")}
        for item in proposed.get(field) or []:
            current = stored.get(item.get("id"))
            if current is None:
                model = entry_model(kind, item, fallback, vectors, new=True)
                if keep_new_ids:
                    model.id = item.get("id") or None
                upserts.append(model)
                continue
            keep.add(item["id"])
            model = entry_model(kind, item, fallback, vectors)
            if _comparable(model) != _comparable(entry_model(kind, current, base_fallback)):
                upserts.append(model)
    deleted = [
        item["id"]
        for _, field in ENTRY_FIELDS
        for item in base.get(field) or []
        if item.get("id") and item["id"] not in keep and not item.get("archived")
    ]
    last_chat_time = None
    if time_key(proposed.get("last_chat_time")) > time_key(base.get("last_chat_time")):
        last_chat_time = aware_time(proposed["last_chat_time"])
    anchors = None
    if (proposed.get("anchors") or []) != (base.get("anchors") or []):
        anchors = topic_anchors(proposed)

    def changed(key: str) -> Any:
        value = proposed.get(key)
        return value if value is not None and value != base.get(key) else None

    return TopicUpdate(
        topic_id=base["id"],
        expected_version=int(base["version"]),
        topic_summary=changed("topic_summary"),
        topic_description=changed("topic_description"),
        upsert_entries=upserts,
        delete_entry_ids=deleted,
        add_sources=topic_sources(proposed),
        last_chat_time=last_chat_time,
        embedding=vector_values(embedding),
        anchors=anchors,
    )


def mark_topics(
    cursor: Any, topic_ids: list[str], marks: dict[str, Any], *, committed: bool = True
) -> None:
    """Merge Add's own fields into topics.extra; `committed` stamps the publication time.

    S3's attach_plan marks a new Topic with its planning fields only: its summary and entries
    are published by S4, which is when `committed_at` (List's visibility mark) is written."""
    if not topic_ids:
        return
    from psycopg2.extras import Json

    cursor.execute(
        sql.MARK_TOPICS,
        (
            Json({key: value for key, value in marks.items() if value is not None}),
            committed,
            topic_ids,
        ),
    )
