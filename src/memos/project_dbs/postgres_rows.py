"""Read side of the PostgreSQL backend: tuple decoding and row assembly.

Shared by PostgresProjectDB and the writer; everything here runs on a plain tuple cursor.
"""

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import (
    AnyEntry,
    ConflictCard,
    Decision,
    DecisionCard,
    EntryStatus,
    Experience,
    Timeline,
    Topic,
)
from memos.project_dbs.lookup import execute_lookup
from memos.project_dbs.pool import execute_search
from memos.project_dbs.sql import _ENTRY_COLS as _ENTRY_COLS
from memos.project_dbs.sql import _ENTRY_NAMES, _TOPIC_NAMES
from memos.project_dbs.sql import _TOPIC_COLS as _TOPIC_COLS
from memos.project_dbs.sql import SCHEMA as SCHEMA


ENTRY_TYPES = {"decision": Decision, "experience": Experience, "timeline": Timeline}
TOPIC_FIELDS = {"decision": "decisions", "experience": "experiences", "timeline": "timeline"}


def topic_from_row(row: tuple) -> Topic:
    return Topic.model_validate(dict(zip(_TOPIC_NAMES, row, strict=True)))


def _entry_data(row: tuple) -> dict:
    data = dict(zip(_ENTRY_NAMES, row, strict=True))
    data["user_ids"] = list(data["user_ids"])
    return data


def entry_from_row(
    row: tuple, children: tuple[list[DecisionCard], list[ConflictCard]] | None = None
) -> AnyEntry:
    """Build the entry model; children are (history, conflicts) for decisions."""
    return entry_from_data(_entry_data(row), children)


def entry_from_data(
    data: dict, children: tuple[list[DecisionCard], list[ConflictCard]] | None = None
) -> AnyEntry:
    """Expose a conflict's own evidence using the same sources list as an active decision."""
    if data["status"] == EntryStatus.CONFLICT:
        extra = data["extra"]
        if extra.get("source") and not extra.get("sources"):
            data["extra"] = {**extra, "sources": [extra["source"]]}
    elif children is not None:
        data["history"], data["conflicts"] = children
    return ENTRY_TYPES[data["entry_type"]].model_validate(data)


def load_children(
    cur: Any, decision_ids: list[str], schema: str = SCHEMA
) -> dict[str, tuple[list[DecisionCard], list[ConflictCard]]]:
    """history (ARCHIVED) and conflicts (CONFLICT) per decision, oldest chat_time first."""
    children: dict[str, tuple[list, list]] = {d: ([], []) for d in decision_ids}
    if not decision_ids:
        return children
    execute_lookup(cur, sql.decision_children(schema), (list(decision_ids),), "decision_children")

    def child(row):
        data = _entry_data(row)
        subject = data["extra"].get("subject")
        return data, {
            **data["extra"],
            "id": data["id"],
            "subject": subject if isinstance(subject, str) else None,
            "content": data["content"],
            "chat_time": data["chat_time"],
            "user_ids": data["user_ids"],
            "create_time": data["create_time"],
        }

    archived = {}
    for row in cur.fetchall():
        data, card = child(row)
        history, conflicts = children[data["parent_decision_id"]]
        if data["status"] == EntryStatus.CONFLICT:
            conflicts.append(ConflictCard.model_validate(card))
        else:
            version = DecisionCard.model_validate(card)
            history.append(version)
            archived[version.id] = version
    if archived:
        # History points directly to the current owner, even after another swap.
        # Objections therefore require just one more batched lookup.
        execute_lookup(cur, sql.decision_children(schema), (list(archived),), "history_conflicts")
        for row in cur.fetchall():
            data, card = child(row)
            if data["status"] == EntryStatus.CONFLICT:
                archived[data["parent_decision_id"]].conflicts.append(
                    ConflictCard.model_validate(card)
                )
    return children


def entries_from_rows(
    cur: Any, rows: list[tuple], with_children: bool, schema: str = SCHEMA
) -> list[AnyEntry]:
    """Entry models in row order; decisions get their child rows when with_children."""
    if not with_children:
        return [entry_from_row(row) for row in rows]
    data = [dict(zip(_ENTRY_NAMES, row, strict=True)) for row in rows]
    decision_ids = [
        d["id"] for d in data if d["entry_type"] == "decision" and d["status"] == EntryStatus.ACTIVE
    ]
    children = load_children(cur, decision_ids, schema)
    return [entry_from_row(row, children.get(d["id"])) for row, d in zip(rows, data, strict=True)]


def attach_entries(topics: dict[str, Topic], entries: list[AnyEntry]) -> None:
    """Append each entry to every Topic of it that is in `topics`.

    An entry may belong to several Topics and a preview query fans it out once per Topic,
    so a (topic, entry) pair is appended at most once.
    """
    seen: set[tuple[str, str]] = set()
    for entry in entries:
        for topic_id in entry.topic_ids:
            topic = topics.get(topic_id)
            if topic is None:
                continue
            if (topic_id, entry.id) in seen:
                continue
            seen.add((topic_id, entry.id))
            getattr(topic, TOPIC_FIELDS[entry.entry_type]).append(entry)


def load_entries_by_id(cur: Any, entry_ids: list[str], schema: str = SCHEMA) -> dict[str, AnyEntry]:
    """Entries with children, keyed by id; unknown ids are skipped."""
    if not entry_ids:
        return {}
    execute_search(cur, "entry_details", sql.entries_by_id(schema), (list(entry_ids),))
    rows = cur.fetchall()
    return {e.id: e for e in entries_from_rows(cur, rows, with_children=True, schema=schema)}
