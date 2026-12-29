"""Public search and detail projections of a writer's committed topic snapshot."""

import os

from datetime import datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from memos.project_dbs.evidence import source_records, source_user_ids
from memos.project_dbs.item import TimeRange, TopicFilter
from memos.project_dbs.postgres_rows import TOPIC_FIELDS as ENTRY_FIELDS
from memos.project_memory.types import MERGE_CARD_FIELDS


SEARCH_WINDOW_SECONDS = 0.35


def budget(seconds: float) -> float:
    """Scale a retrieval time budget. MEMOS_PROJECT_RETRIEVAL_TIME_SCALE defaults to 1 (production
    budgets); a remote database or embedding service in tests and evaluations may need more."""
    return seconds * float(os.getenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE") or 1)


def lookup_timeout() -> float:
    """The project GET budget in seconds, scaled like the other retrieval budgets."""
    # A bad setting must never disable PostgreSQL's signed 32-bit statement_timeout.
    max_ms = 2**31 - 1
    try:
        milliseconds = int(os.getenv("PROJECT_MEMORY_GET_TIMEOUT_MS") or 1500)
    except ValueError:
        milliseconds = 1500
    seconds = (milliseconds if 0 < milliseconds <= max_ms else 1500) / 1000
    try:
        scaled = budget(seconds)
    except ValueError:
        return seconds
    return scaled if 0 < scaled <= max_ms / 1000 else seconds


def default_timezone() -> tzinfo:
    configured = (os.getenv("PROJECT_MEMORY_NAIVE_TZ") or "UTC").strip() or "UTC"
    if configured.startswith(("+", "-")):
        offset = time.fromisoformat("00:00:00" + configured).tzinfo
        if offset is not None:
            return offset
        raise ValueError("Invalid project memory timezone offset")
    return ZoneInfo(configured)


def timestamp(value: str) -> datetime:
    when = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return when if when.tzinfo else when.replace(tzinfo=default_timezone())


def parse_time_filter(condition: dict) -> TopicFilter:
    """Translate a MemOS filter expression, preserving its AND/OR grouping."""
    if not isinstance(condition, dict) or not condition:
        raise ValueError("Expected a non-empty project filter condition")
    for operator, field in (("and", "all_of"), ("or", "any_of")):
        if operator in condition:
            children = condition[operator]
            if len(condition) != 1 or not isinstance(children, list) or not children:
                raise ValueError(f"Expected a non-empty list of conditions under '{operator}'")
            return TopicFilter(**{field: [parse_time_filter(child) for child in children]})

    fields = {"created_at": "create_time", "updated_at": "update_time"}
    ranges = {}
    for key, bounds in condition.items():
        if key not in fields:
            raise ValueError("Project filters support only created_at and updated_at")
        if isinstance(bounds, str):
            bounds = {"eq": bounds}
        if (
            not isinstance(bounds, dict)
            or not bounds
            or bounds.keys() - TimeRange.model_fields.keys()
        ):
            raise ValueError("Invalid project time filter comparison")
        if not all(isinstance(value, str) for value in bounds.values()):
            raise ValueError("Expected an ISO date or timestamp")
        ranges[fields[key]] = TimeRange(**{op: timestamp(value) for op, value in bounds.items()})
    return TopicFilter(**ranges)


def time_key(row: dict) -> tuple:
    value = row.get("time") or row.get("chat_time") or ""
    try:
        return 1, timestamp(value)
    except ValueError:
        return 0, value


def quote_sources(record: dict, field: str = "sources") -> list[dict]:
    return [
        {
            **{key: source.get(key) for key in ("conversation_id", "message_id", "quote")},
            "user_ids": source_user_ids(source),
        }
        for source in source_records(record, field)
    ]


def topic_sources(sources: list[dict]) -> list[dict]:
    return [
        {
            "conversation_id": source.get("conversation_id"),
            "user_ids": source_user_ids(source),
            "agent_id": source.get("agent_id"),
        }
        for source in sources
    ]


def experience_sources(sources: list[dict]) -> list[dict]:
    fields = (
        "message_id",
        "conversation_id",
        "chat_time",
        "content",
        "segment_id",
        "signal",
        "action",
        "quality_score",
        "type",
        "role",
        "injected",
    )
    return [
        {
            **{field: source[field] for field in fields if field in source},
            "user_ids": source_user_ids(source),
        }
        for source in sources
    ]


def entry_view(kind: str, payload: dict, full: bool) -> dict:
    common = ("id", "content", "time", "user_ids")
    data = {k: payload[k] for k in common if k in payload}
    if full and kind in ("decision", "timeline"):
        data["sources"] = quote_sources(payload)
    if kind == "decision":
        if "update_time" in payload:
            data["update_time"] = payload["update_time"]
        for key in ("history", "conflicts"):
            versions = payload.get(key, [])
            if versions:
                rendered = []
                for version in sorted(versions, key=time_key):
                    item = {k: version[k] for k in ("content", "time", "user_ids")}
                    if full:
                        item["sources"] = quote_sources(version) or quote_sources(version, "source")
                    if key == "conflicts" and version.get("id"):
                        item["id"] = version["id"]
                    if key == "history":
                        item["reason"] = version.get("reason") or None
                        if version.get("conflicts"):
                            item["conflicts"] = entry_view(
                                "decision", {"conflicts": version["conflicts"]}, full
                            )["conflicts"]
                        if full:
                            item["change_sources"] = quote_sources(
                                version, "change_sources"
                            ) or quote_sources(version, "change_source")
                    rendered.append(item)
                data[key] = rendered
    elif kind == "experience":
        data.update(
            {
                k: payload[k]
                for k in (
                    "task_intent",
                    "lifecycle",
                    "exp_status",
                    "confidence",
                    "card",
                    "version",
                    "sources",
                )
                if k in payload
            }
        )
        evidence = [
            s
            for s in data.get("sources", [])
            if s.get("signal") not in (None, "", "none") and s.get("chat_time")
        ]
        if "exp_status" in data or data.get("lifecycle") in {"active", "stale"}:
            last_support = max((time_key(row) for row in evidence), default=(0, ""))
            stale = last_support[0] and last_support[1] < datetime.now(timezone.utc) - timedelta(
                days=90
            )
            data["lifecycle"] = "stale" if stale else "active"
        if full:
            card = data["card"]
            data["card"] = {field: card.get(field) for field in MERGE_CARD_FIELDS}
            data["card"]["anchors"] = card.get("anchors") or []
            data["sources"] = experience_sources(data.get("sources", []))
        else:
            for field in ("card", "sources", "version"):
                data.pop(field, None)
    return data


def topic_detail(header: dict, space: str, entries: list[tuple], full: bool) -> dict:
    data = {k: v for k, v in header.items() if full or k not in ("sources", "create_time")}
    data.update(space_id=space)
    if full:
        data["sources"] = topic_sources(data["sources"])
    for kind, field in ENTRY_FIELDS.items():
        values = [entry_view(k, v, full) for k, v in entries if k == kind]
        data[field] = sorted(values, key=time_key) if kind == "timeline" else values
    return data
