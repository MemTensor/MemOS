"""Write side of the PostgreSQL backend: the transactional change-set writer.

write_change_set runs inside the caller's transaction, so Add can commit topics together with
its own tables; PostgresProjectDB.apply_changes opens a transaction and calls it.

By default a change set is fenced by topics.version (TopicUpdate.expected_version). Add's entry
commit opts into entry lanes instead (`entry_lanes=True`, design figure 15): the topic header
fields Add touches merge commutatively (sources and anchors as unions, last_chat_time as the
later time) without the version fence, topics.version moves only when the summary or
description is rewritten, and the entries are applied per type, each type ("lane") under its
own savepoint: timeline only inserts, experience and decision changes are checked against the
entry row's own version.
"""

import json
import uuid

from collections.abc import Generator, Iterable
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Literal

from memos.configs.project_memory_limits import LIMITS, cut_at_sentence
from memos.project_dbs.exceptions import (
    EntryNotFoundError,
    SpaceClearedError,
    SpaceNotFoundError,
    TopicNotFoundError,
    VersionConflictError,
)
from memos.project_dbs.item import (
    AnyEntry,
    ConflictCard,
    DecisionCard,
    EntryStatus,
    JsonPart,
    Source,
    TopicChangeResult,
    TopicChangeSet,
    TopicCreate,
    TopicUpdate,
)
from memos.project_dbs.postgres_rows import SCHEMA
from memos.project_dbs.ranking import RankSignals, rank_time


EXPERIENCE_SEPARATOR = "｜"
_CARD_COLUMNS = {"id", "content", "chat_time", "user_ids", "embedding"}

_INSERT_ENTRY = """INSERT INTO {schema}.project_entries (id, topic_ids, space_id, entry_type,
        status, parent_decision_id, content, chat_time, user_ids, extra, embedding,
        create_time, update_time) VALUES %s"""
# Lanes in the order they are applied; each is one entry type.
LANES: tuple[Literal["timeline", "experience", "decision"], ...] = (
    "timeline",
    "experience",
    "decision",
)
_ENTRY_TEMPLATE = "(%s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s::vector, %s, %s)"


@contextmanager
def tuple_cursor(cursor: Any) -> Generator[Any, None, None]:
    """A plain tuple cursor on the caller's connection (and so its transaction); Add hands
    in RealDictCursor cursors."""
    import psycopg2.extensions

    if type(cursor) is psycopg2.extensions.cursor:
        yield cursor
        return
    with cursor.connection.cursor(cursor_factory=psycopg2.extensions.cursor) as cur:
        yield cur


# ---------- derived columns ----------
def merge_sources(existing: Iterable[dict], added: Iterable[Source]) -> list[dict]:
    """Append sources, one item per source conversation, first-seen order.

    Items with a conversation_id merge by (conversation_id, agent_id), unioning user_ids;
    items without one merge only when member list and agent are the same."""
    merged: list[dict] = []
    index: dict[str, int] = {}
    for raw in [*existing, *(s.model_dump(mode="json") for s in added)]:
        item = Source.model_validate(raw).model_dump(mode="json")
        if item["conversation_id"]:
            key = json.dumps([item["conversation_id"], item["agent_id"]])
        else:
            key = json.dumps([None, item["agent_id"], sorted(item["user_ids"])])
        if key not in index:
            index[key] = len(merged)
            merged.append(item)
            continue
        kept = merged[index[key]]
        for user in item["user_ids"]:
            if user not in kept["user_ids"]:
                kept["user_ids"].append(user)
        for name, value in item.items():
            kept.setdefault(name, value)
    return merged


def conversation_ids(sources: Iterable[dict]) -> list[str]:
    """topics.conversation_ids: non-empty conversation_id of each source, deduplicated."""
    return list(dict.fromkeys(s["conversation_id"] for s in sources if s.get("conversation_id")))


def anchor_keys(anchors: Iterable[JsonPart | dict]) -> list[str]:
    """topics.anchor_keys: each anchor's non-empty string `key`, else the anchor as canonical
    JSON (sorted keys); deduplicated, first-seen order. Placeholder until the algorithm fixes
    the anchor structure."""
    keys = []
    for anchor in anchors:
        data = anchor.model_dump(mode="json") if isinstance(anchor, JsonPart) else anchor
        key = data.get("key") if isinstance(data, dict) else None
        keys.append(
            key
            if isinstance(key, str) and key
            else json.dumps(data, sort_keys=True, ensure_ascii=False)
        )
    return list(dict.fromkeys(keys))


_RELOCATION_HINTS = ("line_hint", "snippet_sha256", "observed_ref")


def _anchor_dict(anchor: JsonPart | dict) -> dict:
    return anchor.model_dump(mode="json") if isinstance(anchor, JsonPart) else dict(anchor)


def _anchor_key(data: dict) -> str:
    key = data.get("key")
    return key if isinstance(key, str) and key else json.dumps(data, sort_keys=True)


def _observations(data: dict) -> list[str]:
    ids = [data.get("observation_id"), *(data.get("observation_ids") or [])]
    return list(dict.fromkeys(i for i in ids if isinstance(i, str) and i))


def _merge_anchor(kept: dict, new: dict) -> dict:
    out = dict(kept)
    if new.get("strength") == "strong":
        out["strength"] = "strong"
    for name in _RELOCATION_HINTS:
        if out.get(name) is None and new.get(name) is not None:
            out[name] = new[name]
    observations = list(dict.fromkeys(_observations(kept) + _observations(new)))
    if len(observations) > 1:
        out["observation_ids"] = observations
    refs = list(kept.get("source_refs") or [])
    seen = {json.dumps(ref, sort_keys=True) for ref in refs}
    for ref in new.get("source_refs") or []:
        if json.dumps(ref, sort_keys=True) not in seen:
            refs.append(ref)
            seen.add(json.dumps(ref, sort_keys=True))
    out["source_refs"] = refs
    # Verification comes from readers (Add writes unchecked): keep whichever side has it.
    if out.get("validation", "unchecked") == "unchecked" and new.get("validation") not in (
        None,
        "unchecked",
    ):
        out["validation"], out["checked_at"] = new["validation"], new.get("checked_at")
    for name in ("confirm_count", "contradict_count"):
        out[name] = max(int(kept.get(name) or 0), int(new.get(name) or 0))
    return out


def merge_anchors(
    existing: Iterable[JsonPart | dict], added: Iterable[JsonPart | dict]
) -> list[dict]:
    """topics.anchors merged by `key` as a union: one anchor per key, first-seen order.

    An anchor seen again keeps its fields, becomes strong when either observation is, gains
    the other's observation ids (`observation_ids`, so entry citations still resolve) and
    source refs, and fills unset relocation hints (line_hint, snippet_sha256, observed_ref).
    Verification state (validation, checked_at, the counts) written by a reader is kept. The
    keys and observations merged do not depend on the order of the writers."""
    merged: dict[str, dict] = {}
    for raw in [*existing, *added]:
        data = _anchor_dict(raw)
        key = _anchor_key(data)
        merged[key] = _merge_anchor(merged[key], data) if key in merged else data
    return list(merged.values())


def experience_content(card: JsonPart) -> str:
    """content of an experience: task, problem and apply_steps joined, within the
    experience limit of memos.configs.project_memory_limits."""
    data = card.model_dump()
    parts = (str(data[k]) for k in ("task", "problem", "apply_steps") if data.get(k))
    return cut_at_sentence(EXPERIENCE_SEPARATOR.join(parts), LIMITS.experience)[0]


# ---------- entry rows ----------
def entry_status(entry: AnyEntry) -> int:
    """Status written for an upserted entry: experiences honour ARCHIVED (retired) and
    ACTIVE; everything else is written ACTIVE (decision child rows come from history /
    conflicts, never from the caller's status)."""
    if entry.entry_type == "experience" and entry.status == EntryStatus.ARCHIVED:
        return int(EntryStatus.ARCHIVED)
    return int(EntryStatus.ACTIVE)


def _overwritable(entry: AnyEntry) -> list[int]:
    """Stored statuses an upsert by id may replace: a retired experience can be
    re-activated; other types only replace ACTIVE rows."""
    if entry.entry_type == "experience":
        return [int(EntryStatus.ACTIVE), int(EntryStatus.ARCHIVED)]
    return [int(EntryStatus.ACTIVE)]


def _entry_values(entry: AnyEntry) -> tuple:
    """(entry_type, content, chat_time, user_ids, extra, embedding) of an ACTIVE row."""
    content = entry.content
    if entry.entry_type == "experience":
        content = experience_content(entry.extra.card)
    return (
        entry.entry_type,
        content,
        entry.chat_time,
        list(entry.user_ids),
        json.dumps(entry.extra.model_dump(mode="json")),
        entry.embedding,
    )


def _card_values(card: DecisionCard | ConflictCard) -> tuple:
    """(content, chat_time, user_ids, extra, embedding) of a child row."""
    extra = card.model_dump(mode="json", exclude=_CARD_COLUMNS, exclude_none=True)
    return card.content, card.chat_time, list(card.user_ids), json.dumps(extra), card.embedding


def _insert_rows(
    cur: Any, rows: list[tuple], schema: str = SCHEMA, *, skip_existing: bool = False
) -> None:
    if rows:
        from psycopg2.extras import execute_values

        sql = _INSERT_ENTRY.format(schema=schema)
        if skip_existing:
            sql += " ON CONFLICT (id) DO NOTHING"
        # Parents precede their children, and each page finishes before the next starts.
        execute_values(cur, sql, rows, template=_ENTRY_TEMPLATE)


def new_entry_id(entry_type: str) -> str:
    """Entry ids carry their type, as topic ids carry topic_: decision_, experience_ or
    timeline_ (decision child rows are decision_ too)."""
    return f"{entry_type}_{uuid.uuid4().hex}"


def stable_entry_id(entry_type: str, seed: str) -> str:
    """The id `new_entry_id` would give, derived from `seed`: a writer that commits the same
    entry again (a retried Add stage) names the same row."""
    return f"{entry_type}_{uuid.uuid5(uuid.NAMESPACE_URL, f'memos-project-entry:{seed}').hex}"


def _new_rows(
    space_id: str,
    topic_id: str | None,
    entries: list[AnyEntry],
    stamp: datetime,
    *,
    keep_ids: bool = False,
) -> list[tuple]:
    """Rows for new ACTIVE entries plus their decision child rows. `keep_ids` inserts an entry
    under the id it carries (entry lanes). `topic_id=None` writes an entry that is not filed
    into any Topic yet (a staged Episode's commit): its topic_ids is the empty array."""
    topic_ids = [topic_id] if topic_id else []
    rows, children = [], []
    for entry in entries:
        entry_id = (entry.id if keep_ids else None) or new_entry_id(entry.entry_type)
        entry_type, content, chat_time, user_ids, extra, embedding = _entry_values(entry)
        # Only attached S4 experience inserts carry the complete, fenced assignment.
        members = topic_ids
        if keep_ids and entry_type == "experience" and topic_id and entry.topic_ids:
            members = list(dict.fromkeys([topic_id, *entry.topic_ids]))
        rows.append(
            (entry_id, members, space_id, entry_type, entry_status(entry), None, content,
             chat_time, user_ids, extra, embedding, stamp, stamp)
        )  # fmt: skip
        if entry.entry_type == "decision":
            cards = [(EntryStatus.ARCHIVED, c) for c in entry.history]
            cards += [(EntryStatus.CONFLICT, c) for c in entry.conflicts]
            for status, card in cards:
                if card.id is not None:
                    raise EntryNotFoundError(f"Child row not found for a new decision: {card.id}")
                children.append(_child_row(space_id, topic_id, entry_id, status, card, stamp))
    return rows + children


def _child_row(
    space_id: str,
    topic_id: str | None,
    decision_id: str,
    status: EntryStatus,
    card: DecisionCard | ConflictCard,
    stamp: datetime,
) -> tuple:
    content, chat_time, user_ids, extra, embedding = _card_values(card)
    return (
        new_entry_id("decision"), [topic_id] if topic_id else [], space_id, "decision",
        int(status), decision_id, content, chat_time, user_ids, extra, embedding, stamp,
        stamp,
    )  # fmt: skip


def write_unfiled_entries(
    cursor: Any,
    space_id: str,
    entries: list[AnyEntry],
    now: datetime | None = None,
    schema: str = SCHEMA,
) -> list[str]:
    """Write new entries that belong to no Topic (a staged Episode's commit).

    They are first-class rows: readable by id, recallable across the Space, and attached to a
    Topic later by `_attach_unfiled_entries` when Formation files their Episode. Returns the
    ids written.
    """
    if not entries:
        return []
    with tuple_cursor(cursor) as cur:
        stamp = now
        if stamp is None:
            cur.execute("SELECT clock_timestamp()")
            stamp = cur.fetchone()[0]
        rows = _new_rows(space_id, None, entries, stamp)
        _insert_rows(cur, rows, schema)
    # _new_rows puts the inputs first, followed by their history and conflict rows.
    return [row[0] for row in rows[: len(entries)]]


def _replace_children(
    cur: Any,
    space_id: str,
    topic_id: str,
    decision: AnyEntry,
    stamp: datetime,
    schema: str,
) -> None:
    """Append history and replace conflicts, preserving IDs of existing child rows.

    A history item whose id names a CONFLICT child row resolves it in place: that row becomes
    ARCHIVED (status 1) and gains the reason and change_source, instead of a new row being
    inserted. A member supports at most one conclusion, so the current row and the conflict
    rows cannot share a user (the ChangeSet gate)."""
    cur.execute(
        f"SELECT id, status FROM {schema}.project_entries WHERE parent_decision_id = %s",
        (decision.id,),
    )
    existing = dict(cur.fetchall())
    kept = [c for c in decision.conflicts if c.id is not None]
    for card in kept:
        if existing.get(card.id) != EntryStatus.CONFLICT:
            raise EntryNotFoundError(f"Conflict row not found in decision {decision.id}: {card.id}")
    holders = set(decision.user_ids)
    for card in decision.conflicts:
        if shared := holders & set(card.user_ids):
            raise ValueError(
                f"Decision {decision.id}: members {sorted(shared)} support both the current "
                "conclusion and a conflicting one"
            )
        holders.update(card.user_ids)
    new_rows = []
    resolved: dict[str, DecisionCard] = {}
    for card in decision.history:
        if card.id is None:
            new_rows.append(
                _child_row(space_id, topic_id, decision.id, EntryStatus.ARCHIVED, card, stamp)
            )
        elif existing.get(card.id) == EntryStatus.ARCHIVED:
            continue  # history is append-only: an existing row stays as it was read
        elif existing.get(card.id) == EntryStatus.CONFLICT:
            resolved[card.id] = card
        else:
            raise EntryNotFoundError(f"History row not found in decision {decision.id}: {card.id}")
    if clash := set(resolved) & {c.id for c in kept}:
        raise ValueError(
            f"Decision {decision.id}: child rows {sorted(clash)} are both resolved and still "
            "conflicting"
        )
    cur.execute(
        f"""DELETE FROM {schema}.project_entries
            WHERE parent_decision_id = %s AND status = %s AND NOT (id = ANY(%s))""",
        (
            decision.id,
            int(EntryStatus.CONFLICT),
            [c.id for c in kept] + list(resolved),
        ),
    )
    for row_id, card in resolved.items():
        extra = card.model_dump(mode="json", exclude=_CARD_COLUMNS, exclude_none=True)
        cur.execute(
            f"""UPDATE {schema}.project_entries
                SET status = %s, extra = extra || %s::jsonb, version = version + 1,
                    update_time = %s
                WHERE id = %s AND status = %s""",
            (
                int(EntryStatus.ARCHIVED),
                json.dumps(extra),
                stamp,
                row_id,
                int(EntryStatus.CONFLICT),
            ),
        )
    for card in kept:
        cur.execute(
            f"""UPDATE {schema}.project_entries SET content = %s, chat_time = %s,
                    user_ids = %s, extra = %s::jsonb, embedding = %s::vector,
                    version = version + 1, update_time = %s
                WHERE id = %s""",
            (*_card_values(card), stamp, card.id),
        )
    for card in decision.conflicts:
        if card.id is None:
            new_rows.append(
                _child_row(space_id, topic_id, decision.id, EntryStatus.CONFLICT, card, stamp)
            )
    _insert_rows(cur, new_rows, schema)


def _overwrite_entry(
    cur: Any,
    space_id: str,
    topic_id: str,
    entry: AnyEntry,
    stamp: datetime,
    schema: str,
) -> None:
    """Replace an entry whole (a missing embedding clears the vector); the type cannot
    change. Experiences may be retired or re-activated through status."""
    entry_type, content, chat_time, user_ids, extra, embedding = _entry_values(entry)
    cur.execute(
        f"""UPDATE {schema}.project_entries SET content = %s, chat_time = %s, user_ids = %s,
                extra = %s::jsonb, embedding = %s::vector, status = %s, version = version + 1,
                update_time = %s
            WHERE id = %s AND %s = ANY(topic_ids) AND status = ANY(%s) AND entry_type = %s
              AND parent_decision_id IS NULL""",
        (content, chat_time, user_ids, extra, embedding, entry_status(entry), stamp, entry.id,
         topic_id, _overwritable(entry), entry_type),
    )  # fmt: skip
    if cur.rowcount == 0:
        raise EntryNotFoundError(f"{entry_type} entry not found in topic {topic_id}: {entry.id}")
    if entry_type == "decision":
        _replace_children(cur, space_id, topic_id, entry, stamp, schema)


# ---------- entry lanes ----------
def _apply_lane(
    cur: Any,
    space_id: str,
    lane: str,
    upserts: list[tuple[str, AnyEntry]],
    deletes: list[tuple[str, list[str]]],
    stamp: datetime,
    schema: str,
) -> list[dict[str, Any]]:
    """One entry type of the updated topics. An entry whose id no row holds is inserted under
    that id (stable ids make a retried commit name the same row; no id: a new one). A stored
    timeline entry is left as it is (timeline only appends). A stored experience or decision is
    replaced only while its row version still equals `entry.version` (the version read with
    it); decisions append history rows and replace conflicts with the same version fence.

    An entry that cannot be merged is returned as a failure (`topic_id`, `entry_type`,
    `entry_ids`, `reason`) instead of rolling back the lane: the other entries of this commit
    stand, and the caller can retry the failed ones."""
    ids = [entry.id for _, entry in upserts if entry.id]
    stored: dict[str, tuple[str, int]] = {}
    if ids:
        cur.execute(
            f"""SELECT id, topic_ids, version FROM {schema}.project_entries
                WHERE id = ANY(%s) AND parent_decision_id IS NULL ORDER BY id FOR UPDATE""",
            (ids,),
        )
        stored = {row[0]: (row[1], row[2]) for row in cur.fetchall()}
    rows: list[tuple] = []
    failures: list[dict[str, Any]] = []
    for topic_id, entry in upserts:
        held = stored.get(entry.id) if entry.id else None
        if held is None:
            rows += _new_rows(space_id, topic_id, [entry], stamp, keep_ids=True)
            continue
        if topic_id not in held[0]:
            failures.append(
                {
                    "topic_id": topic_id,
                    "entry_type": lane,
                    "entry_ids": [entry.id],
                    "reason": "entry_not_in_topic",
                }
            )
            continue
        if lane == "timeline":
            continue
        if held[1] != entry.version:
            failures.append(
                {
                    "topic_id": topic_id,
                    "entry_type": lane,
                    "entry_ids": [entry.id],
                    "reason": "version_conflict",
                }
            )
            continue
        _overwrite_entry(cur, space_id, topic_id, entry, stamp, schema)
    _insert_rows(cur, rows, schema, skip_existing=lane == "timeline")
    for topic_id, entry_ids in deletes:  # ACTIVE rows of this type only; child rows cascade
        cur.execute(
            f"""DELETE FROM {schema}.project_entries
                WHERE %s = ANY(topic_ids) AND id = ANY(%s) AND status = %s AND entry_type = %s""",
            (topic_id, entry_ids, int(EntryStatus.ACTIVE), lane),
        )
    return failures


def _write_lanes(
    cur: Any, space_id: str, updates: list[TopicUpdate], stamp: datetime, schema: str
) -> list[dict[str, Any]]:
    """Apply the updates' entries type by type, each type under its own savepoint; returns the
    entries that could not be merged (the rest of their lanes is committed)."""
    failures: list[dict[str, Any]] = []
    for lane in LANES:
        upserts = [
            (item.topic_id, entry)
            for item in updates
            for entry in item.upsert_entries
            if entry.entry_type == lane
        ]
        deletes = [(item.topic_id, list(item.delete_entry_ids)) for item in updates]
        deletes = [(topic, ids) for topic, ids in deletes if ids]
        if not upserts and not deletes:
            continue
        savepoint = f"project_entry_lane_{lane}"
        cur.execute(f"SAVEPOINT {savepoint}")
        try:
            failures.extend(_apply_lane(cur, space_id, lane, upserts, deletes, stamp, schema))
        except BaseException:
            cur.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
            raise
        cur.execute(f"RELEASE SAVEPOINT {savepoint}")
    return failures


# ---------- topics ----------
def _create_topic(
    cur: Any,
    space_id: str,
    item: TopicCreate,
    stamp: datetime,
    schema: str,
    *,
    keep_ids: bool = False,
) -> str:
    topic_id = f"topic_{uuid.uuid4().hex}"
    sources = merge_sources([], item.sources)
    cur.execute(
        f"""INSERT INTO {schema}.topics (id, space_id, topic_name, topic_summary,
                topic_description, sources, conversation_ids, embedding, anchors, anchor_keys,
                first_chat_time, last_chat_time, create_time, update_time, commit_time)
            VALUES (%s, %s, %s, %s, %s, %s::jsonb, %s::text[], %s::vector, %s::jsonb,
                    %s::text[], %s, %s, %s, %s, %s)""",
        (
            topic_id,
            space_id,
            item.topic_name,
            item.topic_summary,
            item.topic_description,
            json.dumps(sources),
            conversation_ids(sources),
            item.embedding,
            json.dumps([a.model_dump(mode="json") for a in item.anchors]),
            anchor_keys(item.anchors),
            item.first_chat_time,
            item.last_chat_time,
            stamp,
            stamp,
            stamp,
        ),
    )
    rows = _new_rows(space_id, topic_id, item.entries, stamp, keep_ids=keep_ids)
    _insert_rows(cur, rows, schema)
    return topic_id


def _update_topic(
    cur: Any,
    space_id: str,
    item: TopicUpdate,
    current_sources: list[dict],
    stamp: datetime,
    schema: str,
) -> list[dict]:
    """Returns the merged sources now stored."""
    sources = merge_sources(current_sources, item.add_sources)
    anchors = None if item.anchors is None else [a.model_dump(mode="json") for a in item.anchors]
    cur.execute(
        f"""UPDATE {schema}.topics SET
                topic_summary = COALESCE(%s, topic_summary),
                topic_description = COALESCE(%s, topic_description),
                embedding = CASE WHEN %s THEN %s::vector ELSE embedding END,
                anchors = COALESCE(%s::jsonb, anchors),
                anchor_keys = COALESCE(%s::text[], anchor_keys),
                sources = %s::jsonb,
                conversation_ids = %s::text[],
                last_chat_time = COALESCE(%s, last_chat_time),
                update_time = %s,
                commit_time = %s,
                version = version + 1
            WHERE id = %s AND space_id = %s AND version = %s""",
        (
            item.topic_summary,
            item.topic_description,
            item.embedding is not None,
            item.embedding,
            None if anchors is None else json.dumps(anchors),
            None if anchors is None else anchor_keys(anchors),
            json.dumps(sources),
            conversation_ids(sources),
            item.last_chat_time,
            stamp,
            stamp,
            item.topic_id,
            space_id,
            item.expected_version,
        ),
    )
    if cur.rowcount == 0:
        raise VersionConflictError(
            f"Topic {item.topic_id} changed since version {item.expected_version}"
        )
    if item.delete_entry_ids:  # ACTIVE rows only; child rows cascade
        cur.execute(
            f"""DELETE FROM {schema}.project_entries
                WHERE %s = ANY(topic_ids) AND id = ANY(%s) AND status = %s""",
            (item.topic_id, list(item.delete_entry_ids), int(EntryStatus.ACTIVE)),
        )
    new = [e for e in item.upsert_entries if e.id is None]
    for entry in item.upsert_entries:
        if entry.id is not None:
            _overwrite_entry(cur, space_id, item.topic_id, entry, stamp, schema)
    _insert_rows(cur, _new_rows(space_id, item.topic_id, new, stamp), schema)
    return sources


def _merge_topic_header(
    cur: Any,
    space_id: str,
    item: TopicUpdate,
    current: tuple[list[dict], list[dict]],
    stamp: datetime,
    schema: str,
) -> list[dict]:
    """The topic row of an entry-lane commit: sources and anchors merged into the stored ones
    (unions), last_chat_time the later of the two, no expected_version check; version + 1 only
    when the summary or description is rewritten. Returns the merged sources."""
    sources = merge_sources(current[0], item.add_sources)
    anchors = merge_anchors(current[1], item.anchors or [])
    cur.execute(
        f"""UPDATE {schema}.topics SET
                version = version + CASE
                    WHEN %s::text IS DISTINCT FROM topic_summary AND %s::text IS NOT NULL
                      OR %s::text IS DISTINCT FROM topic_description AND %s::text IS NOT NULL
                    THEN 1 ELSE 0 END,
                topic_summary = COALESCE(%s, topic_summary),
                topic_description = COALESCE(%s, topic_description),
                embedding = CASE WHEN %s THEN %s::vector ELSE embedding END,
                anchors = %s::jsonb,
                anchor_keys = %s::text[],
                sources = %s::jsonb,
                conversation_ids = %s::text[],
                last_chat_time = GREATEST(last_chat_time, COALESCE(%s, last_chat_time)),
                update_time = %s,
                commit_time = %s
            WHERE id = %s AND space_id = %s""",
        (
            item.topic_summary,
            item.topic_summary,
            item.topic_description,
            item.topic_description,
            item.topic_summary,
            item.topic_description,
            item.embedding is not None,
            item.embedding,
            json.dumps(anchors),
            anchor_keys(anchors),
            json.dumps(sources),
            conversation_ids(sources),
            item.last_chat_time,
            stamp,
            stamp,
            item.topic_id,
            space_id,
        ),
    )
    return sources


def forget_topics(cursor: Any, topic_ids: list[str], schema: str = SCHEMA) -> None:
    """Take deleted Topics out of every entry and Episode array in one pass.

    An entry or Episode may belong to several Topics: the deleted ids are dropped from each
    array, and an entry left with none is removed (its children follow the parent's delete).
    Replaces the old `ON DELETE CASCADE` on the single `topic_id` columns."""
    if not topic_ids:
        return
    gone = list(topic_ids)
    # A child row follows its decision's Topics, so re-sync before anything is dropped: a
    # child that only listed a deleted Topic must not disappear while its decision stays.
    cursor.execute(
        f"""UPDATE {schema}.project_entries c SET topic_ids = p.topic_ids
            FROM {schema}.project_entries p
            WHERE c.parent_decision_id = p.id AND c.topic_ids && %s::text[]""",
        (gone,),
    )
    # Entries whose every Topic goes away are removed here. An entry that is not filed into
    # any Topic (`topic_ids = '{}'`, a staged Episode's commit) is not a "leftover" of this
    # delete: the empty array is contained in every array, so it is excluded explicitly.
    cursor.execute(
        f"""DELETE FROM {schema}.project_entries
            WHERE cardinality(topic_ids) > 0 AND topic_ids <@ %s::text[]""",
        (gone,),
    )
    for table in ("project_entries", "episodes"):
        cursor.execute(
            f"""UPDATE {schema}.{table}
                SET topic_ids = ARRAY(SELECT x FROM unnest(topic_ids) AS x WHERE x <> ALL(%s::text[]))
                WHERE topic_ids && %s::text[]""",
            (gone, gone),
        )


def write_change_set(
    cursor: Any,
    change_set: TopicChangeSet,
    *,
    now: datetime | None = None,
    schema: str = SCHEMA,
    entry_lanes: bool = False,
    failures: list[dict[str, Any]] | None = None,
) -> list[TopicChangeResult]:
    """Write one change set inside the caller's transaction; raising leaves the rollback to
    the caller. Locks the space row (FOR KEY SHARE: waits for clear_space) and the updated topics in id order. `now` stamps the server-written times:
    commit_time, the topic create_time (creates) / update_time (creates and updates) and the
    entry create/update_time; default clock_timestamp() after the locks. first_chat_time /
    last_chat_time come from the change set (TopicUpdate.last_chat_time moves last_chat_time
    only when given). Results list creates (ADD)
    then updates (UPDATE). Errors: SpaceNotFoundError, SpaceClearedError,
    TopicNotFoundError, VersionConflictError, EntryNotFoundError. `schema` is where the
    tables are (Add's configurable schema).

    `entry_lanes` (Add's entry commit, see the module docstring): updates skip the
    expected_version check and merge the header commutatively (`_merge_topic_header`); their
    entries are written per type under savepoints (`_write_lanes`), new entries keep the ids
    they carry, and a stored experience or decision is checked against its own row version
    (`Entry.version`, the version it was read at). Creates keep their entries' ids too."""
    space_id = change_set.space_id
    with tuple_cursor(cursor) as cur:
        cur.execute(
            f"SELECT clear_time FROM {schema}.spaces WHERE id = %s FOR KEY SHARE",
            (space_id,),
        )
        row = cur.fetchone()
        if row is None:
            raise SpaceNotFoundError(f"Space not found: {space_id}")
        if row[0] is not None and change_set.accept_time <= row[0]:
            raise SpaceClearedError(
                f"Space {space_id} was cleared at {row[0]}, after the task was accepted"
            )
        current_sources: dict[str, list] = {}
        current_anchors: dict[str, list] = {}
        if change_set.updates:
            # Lock in id order so concurrent change sets cannot deadlock on each other; writers
            # of one topic take turns here, which also serializes its decision lane.
            cur.execute(
                f"""SELECT id, sources, anchors FROM {schema}.topics WHERE id = ANY(%s)
                    AND space_id = %s ORDER BY id FOR NO KEY UPDATE""",
                (sorted({u.topic_id for u in change_set.updates}), space_id),
            )
            for topic_id, sources, anchors in cur.fetchall():
                current_sources[topic_id], current_anchors[topic_id] = sources, anchors
        if now is None:
            cur.execute("SELECT clock_timestamp()")
            now = cur.fetchone()[0]

        results = []
        for item in change_set.creates:
            topic_id = _create_topic(cur, space_id, item, now, schema, keep_ids=entry_lanes)
            results.append(TopicChangeResult(topic_id=topic_id, operation="ADD"))
        for item in change_set.updates:
            if item.topic_id not in current_sources:
                raise TopicNotFoundError(f"Topic not found in space {space_id}: {item.topic_id}")
            if entry_lanes:
                current = (current_sources[item.topic_id], current_anchors[item.topic_id])
                current_sources[item.topic_id] = _merge_topic_header(
                    cur, space_id, item, current, now, schema
                )
            else:
                current_sources[item.topic_id] = _update_topic(
                    cur, space_id, item, current_sources[item.topic_id], now, schema
                )
            results.append(TopicChangeResult(topic_id=item.topic_id, operation="UPDATE"))
        if entry_lanes:
            lane_failures = _write_lanes(cur, space_id, list(change_set.updates), now, schema)
            if failures is not None:
                failures.extend(lane_failures)
        refresh_topic_ranks(cur, [r.topic_id for r in results], schema)
    return results


_RANK_SIGNALS = """
SELECT t.id, t.last_chat_time,
    (SELECT count(*) FROM {schema}.project_entries e
        WHERE t.id = ANY(e.topic_ids) AND e.status = 2),
    (SELECT count(*) FROM {schema}.project_entries e
        WHERE t.id = ANY(e.topic_ids) AND e.entry_type = 'decision' AND e.status = 0),
    (SELECT count(*) FROM {schema}.project_entries e
        WHERE t.id = ANY(e.topic_ids) AND e.entry_type = 'experience' AND e.status = 0
          AND e.extra->>'exp_status' = 'verified'),
    (SELECT count(DISTINCT m.u) FROM (
        SELECT unnest(e.user_ids) AS u FROM {schema}.project_entries e
            WHERE t.id = ANY(e.topic_ids) AND e.status = 0
        UNION ALL
        SELECT jsonb_array_elements_text(CASE jsonb_typeof(COALESCE(s->'user_ids', s->'user_id'))
                WHEN 'array' THEN COALESCE(s->'user_ids', s->'user_id')
                WHEN 'string' THEN jsonb_build_array(COALESCE(s->'user_ids', s->'user_id'))
                ELSE '[]'::jsonb END)
            FROM jsonb_array_elements(t.sources) s) m
        WHERE m.u <> ''),
    cardinality(t.conversation_ids)
FROM {schema}.topics t WHERE t.id = ANY(%s)"""


def refresh_topic_ranks(cursor: Any, topic_ids: list[str], schema: str = SCHEMA) -> None:
    """Recompute topics.extra.rank_time / extra.rank (see ranking.py) for the given topics,
    in the caller's transaction."""
    if not topic_ids:
        return
    from psycopg2.extras import execute_values

    with tuple_cursor(cursor) as cur:
        cur.execute(_RANK_SIGNALS.format(schema=schema), (list(set(topic_ids)),))
        values = []
        for topic_id, last_chat_time, *counts in cur.fetchall():
            key, bonus = rank_time(last_chat_time, RankSignals(*counts))
            values.append((topic_id, key.astimezone(timezone.utc).isoformat(), json.dumps(bonus)))
        execute_values(
            cur,
            f"""UPDATE {schema}.topics t
                SET extra = t.extra || jsonb_build_object('rank_time', v.rank_time,
                                                          'rank', v.rank::jsonb)
                FROM (VALUES %s) AS v(id, rank_time, rank) WHERE t.id = v.id""",
            values,
        )
