"""Read side of the PostgreSQL backend: column lists, filters, ordering and row assembly.

Shared by PostgresProjectDB and the writer; everything here runs on a plain tuple cursor.
"""

from typing import Any

from memos.project_dbs.item import (
    AnyEntry,
    ConflictCard,
    Decision,
    DecisionCard,
    EntryStatus,
    Experience,
    Timeline,
    Topic,
    TopicFilter,
)


SCHEMA = "project_memory"  # the default schema; queries take the configured one


_TOPIC_COLS = (
    "t.id, t.space_id, t.topic_name, t.topic_summary, t.topic_description, "
    "t.sources, t.first_chat_time, t.last_chat_time, t.create_time, t.update_time, t.version, "
    "t.anchors"
)
_TOPIC_NAMES = (
    "id",
    "space_id",
    "topic_name",
    "topic_summary",
    "topic_description",
    "sources",
    "first_chat_time",
    "last_chat_time",
    "create_time",
    "update_time",
    "version",
    "anchors",
)
_ENTRY_COLS = (
    "e.id, e.topic_ids, e.space_id, e.entry_type, e.status, e.parent_decision_id, e.content, "
    "e.chat_time, e.user_ids, e.extra, e.version, e.create_time, e.update_time"
)
_ENTRY_NAMES = (
    "id",
    "topic_ids",
    "space_id",
    "entry_type",
    "status",
    "parent_decision_id",
    "content",
    "chat_time",
    "user_ids",
    "extra",
    "version",
    "create_time",
    "update_time",
)
ENTRY_TYPES = {"decision": Decision, "experience": Experience, "timeline": Timeline}
TOPIC_FIELDS = {"decision": "decisions", "experience": "experiences", "timeline": "timeline"}
_RANGE_OPS = (("eq", "="), ("gt", ">"), ("gte", ">="), ("lt", "<"), ("lte", "<="))

# Topic order of get/memory: latest conversation first, stable for paging.
TOPIC_ORDER = "t.last_chat_time DESC, t.id"
# Entry order of get/memory (list_entries, and the list_topics preview pick): latest
# chat_time first, stable for paging.
RECENT_ORDER = "e.chat_time DESC, e.id"


def filters_sql(
    filters: list[TopicFilter] | None, params: list[Any], columns: dict[str, str]
) -> str:
    """' AND (OR of AND groups)' over the mapped columns; '' when unfiltered.
    columns maps the filter fields create_time / update_time to SQL expressions."""

    def predicate(group: TopicFilter) -> str:
        conditions = []
        for field, column in columns.items():
            time_range = getattr(group, field)
            if time_range is not None:
                for op, sql_op in _RANGE_OPS:
                    value = getattr(time_range, op)
                    if value is not None:
                        conditions.append(f"{column} {sql_op} %s")
                        params.append(value)
        conditions.extend(predicate(child) for child in group.all_of or [])
        if group.any_of is not None:
            alternatives = " OR ".join(predicate(child) for child in group.any_of)
            conditions.append(f"({alternatives or 'FALSE'})")
        return "(" + " AND ".join(conditions) + ")" if conditions else "TRUE"

    return " AND (" + " OR ".join(map(predicate, filters)) + ")" if filters else ""


TOPIC_TIME_COLUMNS = {"create_time": "t.create_time", "update_time": "t.update_time"}
MESSAGE_TIME_COLUMNS = {"create_time": "m.create_time", "update_time": "m.update_time"}
ENTRY_TIME_COLUMNS = {"create_time": "e.create_time", "update_time": "e.update_time"}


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
    data = _entry_data(row)
    data.pop("parent_decision_id")
    entry_type = data.pop("entry_type")
    if entry_type == "decision" and children is not None:
        data["history"], data["conflicts"] = children
    return ENTRY_TYPES[entry_type].model_validate(data)


def load_children(
    cur: Any, decision_ids: list[str], schema: str = SCHEMA
) -> dict[str, tuple[list[DecisionCard], list[ConflictCard]]]:
    """history (ARCHIVED) and conflicts (CONFLICT) per decision, oldest chat_time first."""
    children: dict[str, tuple[list, list]] = {d: ([], []) for d in decision_ids}
    if not decision_ids:
        return children
    cur.execute(
        f"""SELECT {_ENTRY_COLS} FROM {schema}.project_entries e
            WHERE e.parent_decision_id = ANY(%s)
            ORDER BY e.chat_time, e.id """,
        (list(decision_ids),),
    )
    for row in cur.fetchall():
        data = _entry_data(row)
        card = {
            "id": data["id"],
            "content": data["content"],
            "chat_time": data["chat_time"],
            "user_ids": data["user_ids"],
            **data["extra"],
            "create_time": data["create_time"],
        }
        history, conflicts = children[data["parent_decision_id"]]
        if data["status"] == EntryStatus.CONFLICT:
            conflicts.append(ConflictCard.model_validate(card))
        else:
            history.append(DecisionCard.model_validate(card))
    return children


def entries_from_rows(
    cur: Any, rows: list[tuple], with_children: bool, schema: str = SCHEMA
) -> list[AnyEntry]:
    """Entry models in row order; decisions get their child rows when with_children."""
    if not with_children:
        return [entry_from_row(row) for row in rows]
    data = [dict(zip(_ENTRY_NAMES, row, strict=True)) for row in rows]
    decision_ids = [d["id"] for d in data if d["entry_type"] == "decision"]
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
    cur.execute(
        f"SELECT {_ENTRY_COLS} FROM {schema}.project_entries e WHERE e.id = ANY(%s)",
        (list(entry_ids),),
    )
    rows = cur.fetchall()
    return {e.id: e for e in entries_from_rows(cur, rows, with_children=True, schema=schema)}
