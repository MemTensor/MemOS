"""In-memory BaseProjectDB for algorithm and API unit tests. Not for production.

Stores rows the way PostgreSQL does (decision child rows with status / parent_decision_id) and
shares the writer's derivation helpers. Search is not implemented.
"""

import copy
import threading
import uuid

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

from memos.project_dbs.base import BaseProjectDB
from memos.project_dbs.exceptions import (
    EntryNotFoundError,
    SpaceClearedError,
    SpaceNotFoundError,
    TopicNotFoundError,
    UpdateConflictError,
    VersionConflictError,
)
from memos.project_dbs.item import (
    ConflictCard,
    DecisionCard,
    EntryStatus,
    Page,
    Space,
    Topic,
    TopicChangeResult,
)
from memos.project_dbs.postgres_rows import ENTRY_TYPES, TOPIC_FIELDS
from memos.project_dbs.postgres_writer import (
    anchor_keys,
    conversation_ids,
    entry_status,
    experience_content,
    merge_sources,
)


ACTIVE, ARCHIVED, CONFLICT = (int(s) for s in EntryStatus)
_CARD_COLUMNS = {"id", "content", "chat_time", "user_ids", "embedding"}
_last = datetime.min.replace(tzinfo=timezone.utc)


def _now() -> datetime:
    """Strictly increasing, so ordering never depends on clock resolution."""
    global _last
    _last = max(datetime.now(timezone.utc), _last + timedelta(microseconds=1))
    return _last


class FakeProjectDB(BaseProjectDB):
    def __init__(self):
        self._lock = threading.RLock()
        self._spaces: dict[str, Space] = {}
        self._topics: dict[str, dict] = {}  # topic_id -> topics row
        self._rows: dict[str, dict] = {}  # entry id -> project_entries row

    # ---------- spaces ----------
    def _require_space(self, space_id: str) -> Space:
        if space_id not in self._spaces:
            raise SpaceNotFoundError(f"Space not found: {space_id}")
        return self._spaces[space_id]

    def create_space(self, project_id, space_name, instructions=None):
        with self._lock:
            now = _now()
            space = Space(
                id=str(uuid.uuid4()),
                project_id=project_id,
                space_name=space_name,
                instructions=instructions or None,
                create_time=now,
                update_time=now,
            )
            self._spaces[space.id] = space
            return space.model_copy()

    def assert_spaces(self, space_ids) -> list[Space]:
        with self._lock:
            ordered = list(dict.fromkeys(space_ids))
            if not ordered:
                return []
            missing_spaces = [s for s in ordered if s not in self._spaces]
            if missing_spaces:
                raise SpaceNotFoundError(f"Space not found: {missing_spaces}")
            return [self._spaces[s].model_copy() for s in ordered]

    def update_space(self, space_id, space_name=None, instructions=None) -> None:
        with self._lock:
            space = self._spaces.get(space_id)
            if space is None:
                return
            if space_name is not None:
                space.space_name = space_name
            if instructions is not None:
                space.instructions = instructions or None
            space.update_time = _now()

    def delete_space(self, space_id) -> None:
        with self._lock:
            self._spaces.pop(space_id, None)
            self._drop_topics([k for k, v in self._topics.items() if v["space_id"] == space_id])

    def get_space(self, space_id) -> Space | None:
        with self._lock:
            space = self._spaces.get(space_id)
            return space.model_copy() if space else None

    # ---------- row assembly ----------
    def _drop_topics(self, topic_ids: list[str]) -> int:
        dropped = [t for t in topic_ids if self._topics.pop(t, None) is not None]
        gone = set(dropped)
        self._rows = {k: v for k, v in self._rows.items() if v["topic_id"] not in gone}
        return len(dropped)

    def _children(self, decision_id: str) -> tuple[list, list]:
        rows = sorted(
            (r for r in self._rows.values() if r["parent_decision_id"] == decision_id),
            key=lambda r: (r["chat_time"], r["id"]),
        )
        cards = [
            ({"id": r["id"], "content": r["content"], "chat_time": r["chat_time"],
              "user_ids": list(r["user_ids"]), **copy.deepcopy(r["extra"])}, r["status"])
            for r in rows
        ]  # fmt: skip
        history = [DecisionCard.model_validate(c) for c, s in cards if s == ARCHIVED]
        conflicts = [ConflictCard.model_validate(c) for c, s in cards if s == CONFLICT]
        return history, conflicts

    def _entry(self, row: dict, with_children: bool = True):
        data = {k: copy.deepcopy(v) for k, v in row.items() if k != "parent_decision_id"}
        entry_type = data.pop("entry_type")
        if entry_type == "decision" and with_children:
            data["history"], data["conflicts"] = self._children(row["id"])
        return ENTRY_TYPES[entry_type].model_validate(data)

    def _has_conflict(self, decision_id: str) -> bool:
        return any(
            r["parent_decision_id"] == decision_id and r["status"] == CONFLICT
            for r in self._rows.values()
        )

    @staticmethod
    def _recent(rows: list[dict]) -> list[dict]:
        """RECENT_ORDER: chat_time newest first, then id."""
        rows = sorted(rows, key=lambda r: r["id"])
        return sorted(rows, key=lambda r: r["chat_time"], reverse=True)

    def _ordered(self, rows: list[dict], entry_type: str, limit: int | None = None) -> list[dict]:
        """Without a limit: get_topics_detail order. With one: the list_topics preview, the
        `limit` latest rows by chat_time, newest first for every type."""
        if limit is None:
            return sorted(rows, key=lambda r: (r["chat_time"], r["id"]))
        return self._recent(rows)[:limit]

    def _active(self, topic_id: str, entry_type: str) -> list[dict]:
        return [
            r
            for r in self._rows.values()
            if r["topic_id"] == topic_id and r["entry_type"] == entry_type and r["status"] == ACTIVE
        ]

    def _topic(self, topic_id: str, preview_size: int | None, with_entries: bool = True) -> Topic:
        stored = self._topics[topic_id]
        topic = Topic(
            id=topic_id,
            **{k: copy.deepcopy(stored[k]) for k in (
                "space_id", "topic_name", "topic_summary", "topic_description", "sources",
                "first_chat_time", "last_chat_time", "create_time", "update_time", "version",
                "anchors")},
        )  # fmt: skip
        if with_entries:
            for entry_type, field in TOPIC_FIELDS.items():
                rows = self._ordered(self._active(topic_id, entry_type), entry_type, preview_size)
                setattr(topic, field, [self._entry(r, preview_size is None) for r in rows])
        return topic

    @staticmethod
    def _matches(values: dict, filters) -> bool:
        """values maps create_time / update_time to the compared time."""
        if not filters:
            return True
        ops = {
            "eq": lambda a, b: a == b,
            "gt": lambda a, b: a > b,
            "gte": lambda a, b: a >= b,
            "lt": lambda a, b: a < b,
            "lte": lambda a, b: a <= b,
        }

        def matches(group):
            for column in ("create_time", "update_time"):
                time_range = getattr(group, column)
                if time_range is None:
                    continue
                for op, check in ops.items():
                    value = getattr(time_range, op)
                    if value is not None and not check(values[column], value):
                        return False
            return all(matches(child) for child in group.all_of or []) and (
                group.any_of is None or any(matches(child) for child in group.any_of)
            )

        return any(matches(group) for group in filters)

    # ---------- reads ----------
    def list_topics(
        self, space_id, filters=None, page=1, size=10, preview_size=5, *, published_only=False
    ):
        # The fake holds no S3 plan rows: every Topic it has is published.
        with self._lock:
            # Topic filters and order use the conversation times.
            ids = [
                k
                for k, v in self._topics.items()
                if v["space_id"] == space_id
                and self._matches(
                    {"create_time": v["first_chat_time"], "update_time": v["last_chat_time"]},
                    filters,
                )
            ]
            ids.sort()
            ids.sort(key=lambda k: self._topics[k]["last_chat_time"], reverse=True)
            chosen = ids if size is None else ids[(page - 1) * size : page * size]
            items = [self._topic(k, max(preview_size, 0)) for k in chosen]
            return Page[Topic](items=items, total=len(ids), page=page, size=size)

    def list_entries(self, topic_id, entry_type, filters=None, page=1, size=10):
        with self._lock:
            rows = [r for r in self._active(topic_id, entry_type) if self._matches(r, filters)]
            rows = self._recent(rows)
            chosen = [self._entry(r) for r in rows[(page - 1) * size : page * size]]
            return Page(items=chosen, total=len(rows), page=page, size=size)

    def get_topics_detail(self, cur, topic_ids, with_entries=True):
        with self._lock:
            return [
                self._topic(k, None, with_entries)
                for k in dict.fromkeys(topic_ids)
                if k in self._topics
            ]

    def get_entry(self, entry_id):
        with self._lock:
            row = self._rows.get(entry_id)
            if row is None or (row["status"] != ACTIVE and row["parent_decision_id"] is None):
                return None
            return self._entry(self._rows[row["parent_decision_id"] or entry_id])

    # ---------- writes ----------
    @staticmethod
    def _row(space_id, topic_id, entry_type, status, parent, card, extra, now) -> dict:
        return {
            "id": f"{entry_type}_{uuid.uuid4().hex}",
            "topic_id": topic_id,
            "space_id": space_id,
            "entry_type": entry_type,
            "status": status,
            "parent_decision_id": parent,
            "content": card.content,
            "chat_time": card.chat_time,
            "user_ids": list(card.user_ids),
            "extra": extra,
            "version": 1,
            "create_time": now,
            "update_time": now,
        }

    @staticmethod
    def _card_extra(card) -> dict:
        return card.model_dump(mode="json", exclude=_CARD_COLUMNS, exclude_none=True)

    def _add_child(self, rows, space_id, topic_id, decision_id, status, card, now) -> None:
        row = self._row(
            space_id, topic_id, "decision", status, decision_id, card, self._card_extra(card), now
        )
        rows[row["id"]] = row

    def _insert(self, rows: dict, space_id, topic_id, entry, now) -> None:
        extra = entry.extra.model_dump(mode="json")
        status = entry_status(entry)
        row = self._row(space_id, topic_id, entry.entry_type, status, None, entry, extra, now)
        if entry.entry_type == "experience":
            row["content"] = experience_content(entry.extra.card)
        rows[row["id"]] = row
        if entry.entry_type == "decision":
            for status, cards in ((ARCHIVED, entry.history), (CONFLICT, entry.conflicts)):
                for card in cards:
                    if card.id is not None:
                        raise EntryNotFoundError(f"Child row not found: {card.id}")
                    self._add_child(rows, space_id, topic_id, row["id"], status, card, now)

    def _overwrite(self, rows: dict, space_id, topic_id, entry, now) -> None:
        old = rows.get(entry.id)
        if (
            old is None
            or old["topic_id"] != topic_id
            or old["parent_decision_id"] is not None
            or old["status"]
            not in ((ACTIVE, ARCHIVED) if entry.entry_type == "experience" else (ACTIVE,))
            or old["entry_type"] != entry.entry_type
        ):
            raise EntryNotFoundError(f"Active entry not found in topic {topic_id}: {entry.id}")
        old.update(
            content=experience_content(entry.extra.card)
            if entry.entry_type == "experience"
            else entry.content,
            chat_time=entry.chat_time,
            user_ids=list(entry.user_ids),
            extra=entry.extra.model_dump(mode="json"),
            status=entry_status(entry),
            version=old["version"] + 1,
            update_time=now,
        )
        if entry.entry_type != "decision":
            return
        children = {r["id"]: r for r in rows.values() if r["parent_decision_id"] == entry.id}
        for card in entry.history:
            if card.id is None:
                self._add_child(rows, space_id, topic_id, entry.id, ARCHIVED, card, now)
            elif children.get(card.id, {}).get("status") != ARCHIVED:
                raise EntryNotFoundError(f"History row not found: {card.id}")
        kept = {c.id for c in entry.conflicts if c.id is not None}
        for card in entry.conflicts:
            if card.id is None:
                self._add_child(rows, space_id, topic_id, entry.id, CONFLICT, card, now)
                continue
            child = children.get(card.id)
            if child is None or child["status"] != CONFLICT:
                raise EntryNotFoundError(f"Conflict row not found: {card.id}")
            child.update(
                content=card.content,
                chat_time=card.chat_time,
                user_ids=list(card.user_ids),
                extra=self._card_extra(card),
                version=child["version"] + 1,
                update_time=now,
            )
        for child_id, child in children.items():
            if child["status"] == CONFLICT and child_id not in kept:
                del rows[child_id]

    def apply_changes(self, cur, change_set):
        with self._lock:
            space = self._require_space(change_set.space_id)
            if space.clear_time is not None and change_set.accept_time <= space.clear_time:
                raise SpaceClearedError(f"Space {space.id} was cleared after the task was accepted")
            topics, rows = copy.deepcopy(self._topics), copy.deepcopy(self._rows)
            now = _now()
            results = []
            for item in change_set.creates:
                topic_id = f"topic_{uuid.uuid4().hex}"
                sources = merge_sources([], item.sources)
                anchors = [a.model_dump(mode="json") for a in item.anchors]
                topics[topic_id] = {
                    "space_id": space.id,
                    "topic_name": item.topic_name,
                    "topic_summary": item.topic_summary,
                    "topic_description": item.topic_description,
                    "sources": sources,
                    "conversation_ids": conversation_ids(sources),
                    "first_chat_time": item.first_chat_time,
                    "last_chat_time": item.last_chat_time,
                    "create_time": now,
                    "update_time": now,
                    "commit_time": now,
                    "version": 1,
                    "anchors": anchors,
                    "anchor_keys": anchor_keys(anchors),
                    "extra": {},
                }
                for entry in item.entries:
                    self._insert(rows, space.id, topic_id, entry, now)
                results.append(TopicChangeResult(topic_id=topic_id, operation="ADD"))
            for item in change_set.updates:
                stored = topics.get(item.topic_id)
                if stored is None or stored["space_id"] != space.id:
                    raise TopicNotFoundError(f"Topic not found: {item.topic_id}")
                if stored["version"] != item.expected_version:
                    raise VersionConflictError(f"Topic {item.topic_id} changed")
                for field in ("topic_summary", "topic_description", "last_chat_time"):
                    if getattr(item, field) is not None:
                        stored[field] = getattr(item, field)
                if item.anchors is not None:
                    stored["anchors"] = [a.model_dump(mode="json") for a in item.anchors]
                    stored["anchor_keys"] = anchor_keys(stored["anchors"])
                stored["sources"] = merge_sources(stored["sources"], item.add_sources)
                stored["conversation_ids"] = conversation_ids(stored["sources"])
                stored["version"] += 1
                stored["update_time"] = stored["commit_time"] = now
                doomed = {
                    i
                    for i in item.delete_entry_ids
                    if rows.get(i, {}).get("topic_id") == item.topic_id
                    and rows[i]["status"] == ACTIVE
                }
                for row_id in [k for k, r in rows.items() if k in doomed or (
                        r["parent_decision_id"] in doomed)]:  # fmt: skip
                    del rows[row_id]
                for entry in item.upsert_entries:
                    if entry.id is None:
                        self._insert(rows, space.id, item.topic_id, entry, now)
                    else:
                        self._overwrite(rows, space.id, item.topic_id, entry, now)
                results.append(TopicChangeResult(topic_id=item.topic_id, operation="UPDATE"))
            self._topics, self._rows = topics, rows
            return results

    def update_decision(self, decision_id, expected_update_time, content, embedding=None):
        if expected_update_time.tzinfo is None:
            raise ValueError("expected_update_time must be timezone-aware")
        with self._lock:
            row = self._rows.get(decision_id)
            if (
                row is None
                or row["entry_type"] != "decision"
                or row["status"] != ACTIVE
                or row["update_time"] != expected_update_time
            ):
                raise UpdateConflictError(f"Decision {decision_id} changed")
            row.update(content=content, version=row["version"] + 1, update_time=_now())
            self._rows = {
                k: r
                for k, r in self._rows.items()
                if not (r["parent_decision_id"] == decision_id and r["status"] == CONFLICT)
            }

    def delete_topics(self, topic_ids):
        with self._lock:
            self._drop_topics(list(topic_ids))

    def clear_space(self, space_id):
        with self._lock:
            space = self._require_space(space_id)
            space.clear_time = _now()
            # The fake keeps no Episodes.
            self._drop_topics([k for k, v in self._topics.items() if v["space_id"] == space_id])

    # ---------- search: not implemented ----------
    # ---------- transactions: the fake has no transactions; cur is ignored ----------
    @contextmanager
    def transaction(self, timeout_ms=None, *, snapshot=True):
        yield None

    @contextmanager
    def savepoint(self, cur, timeout_ms):
        yield

    def search_topics_by_embedding(
        self, cur, space_ids, query_vec, filters=None, top_k=20, conversation_id=None,
    ):  # fmt: skip
        raise NotImplementedError

    def search_topics_by_fulltext(
        self, cur, space_ids, query_text, filters=None, top_k=20, conversation_id=None,
    ):  # fmt: skip
        raise NotImplementedError

    def search_entries_by_embedding(
        self, cur, space_ids, query_vec, *, filters=None, top_k=None, per_topic=6,
        topic_ids=None, entry_types=None, conversation_id=None,
    ):  # fmt: skip
        raise NotImplementedError

    def search_entries_by_fulltext(
        self, cur, space_ids, query_text, *, filters=None, top_k=None, per_topic=6,
        topic_ids=None, entry_types=None, conversation_id=None,
    ):  # fmt: skip
        raise NotImplementedError

    # ---------- retrieval reads: not implemented (the fake keeps no messages / Episodes) ----------
    def search_episodes_by_fulltext(self, cur, space_ids, query_text, top_k=20):
        raise NotImplementedError

    def search_episodes_by_embedding(self, cur, space_ids, query_vec, top_k=20):
        raise NotImplementedError

    def search_messages_by_fulltext(self, cur, space_ids, query_text, top_k=20):
        raise NotImplementedError

    def get_messages_by_ids(self, cur, space_ids, pairs):
        raise NotImplementedError

    def find_message(self, memory_id, space_ids, conversation_key=None):
        raise NotImplementedError

    def list_conversation_messages(self, conversation_key, space_ids, limit):
        raise NotImplementedError

    def search_message_rows_by_fulltext(
        self, cur, space_ids, query_text, top_k=20, *, filters=None
    ):
        raise NotImplementedError

    def search_message_rows_by_embedding(
        self, cur, space_ids, query_vec, top_k=20, *, filters=None
    ):
        raise NotImplementedError

    def search_turns_by_embedding(self, cur, space_ids, query_vec, top_k=20):
        raise NotImplementedError

    def find_episode(self, memory_id, space_ids, conversation_key=None):
        raise NotImplementedError

    # ---------- Add: not implemented (the fake keeps no Episodes or messages) ----------
    def get_episodes(self, episode_ids):
        raise NotImplementedError

    def list_episode_messages(self, episode_id):
        raise NotImplementedError

    def update_episode(self, cur, episode_id, summary, embedding):
        raise NotImplementedError

    def insert_messages(self, cur, rows):
        raise NotImplementedError

    def list_pending_message_vectors(self, limit=100, max_attempts=3):
        raise NotImplementedError

    def set_message_vectors(self, cur, results):
        raise NotImplementedError

    def list_pending_turns(self, limit=100, max_attempts=3):
        raise NotImplementedError

    def set_turn_vectors(self, cur, results, max_attempts=3):
        raise NotImplementedError

    def list_turn_messages(self, project_id, conversation_key, turn_seq):
        raise NotImplementedError

    def delete_messages(self, cur, project_id, conversation_key, message_ids):
        raise NotImplementedError

    # ---------- Add jobs: not implemented (the fake keeps no Episodes) ----------
    def get_task_jobs(self, task_id):
        raise NotImplementedError

    def claim_job(self, stage, lease):
        raise NotImplementedError

    def advance_job(self, cur, job, target_stage):
        raise NotImplementedError

    def fail_job(self, job, error):
        raise NotImplementedError

    def retry_job(self, job, delay, error, *, count_attempt=True):
        raise NotImplementedError

    def close_due_episodes(self, limit=100, *, cur=None):
        raise NotImplementedError

    def close_open_episodes(self, space_id, conversation_key=None, *, cur=None):
        raise NotImplementedError

    def split_episode(self, cur, current_episode, new_episodes, new_jobs):
        raise NotImplementedError
