"""Public search and detail projections of a writer's committed topic snapshot."""

import os

from datetime import datetime, time, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo


ENTRY_FIELDS = {"decision": "decisions", "experience": "experiences", "timeline": "timeline"}


PROJECT_ITEM_TYPES = frozenset((*ENTRY_FIELDS, "topic"))


def project_selection(
    result_format: str, item_types: list[str] | None
) -> tuple[str, frozenset[str]]:
    kinds = PROJECT_ITEM_TYPES if item_types is None else frozenset(item_types)
    if result_format not in {"topic", "item"} or not kinds or kinds - PROJECT_ITEM_TYPES:
        raise ValueError("Invalid project result format or item types")
    return result_format, kinds


def budget(seconds: float) -> float:
    """Scale a retrieval time budget. MEMOS_PROJECT_RETRIEVAL_TIME_SCALE defaults to 1 (production
    budgets); a remote database or embedding service in tests and evaluations may need more."""
    return seconds * float(os.getenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE") or 1)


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


def parse_topic_filters(filters: dict) -> tuple[str | None, list[tuple[str, str, datetime]]]:
    if set(filters) - {"related_id", "create_time", "update_time"}:
        raise ValueError("Unsupported project topic filter")
    related = filters.get("related_id")
    if "related_id" in filters:
        if isinstance(related, dict) and set(related) == {"contains"}:
            related = related["contains"]
        if not isinstance(related, str) or not related.strip():
            raise ValueError("related_id must be a member or agent ID")
    time_bounds = []
    for field in ("create_time", "update_time"):
        if field in filters:
            bounds = filters[field]
            if (
                not isinstance(bounds, dict)
                or not bounds
                or set(bounds) - {"gte", "gt", "lte", "lt", "eq"}
            ):
                raise ValueError("Invalid topic time filter")
            for op, value in bounds.items():
                if not isinstance(value, str):
                    raise ValueError("Expected an ISO date or timestamp")
                time_bounds.append((field, op, timestamp(value)))
    return related, time_bounds


def time_key(row: dict) -> tuple:
    value = row.get("time") or row.get("chat_time") or ""
    try:
        return 1, timestamp(value)
    except ValueError:
        return 0, value


def decision_source(source: dict) -> dict:
    return {field: source.get(field) for field in ("conversation_id", "message_id", "quote")}


def topic_sources(sources: list[dict]) -> list[dict]:
    return [
        {
            "conversation_id": source.get("conversation_id"),
            "user_id": source["user_id"],
            "agent_id": source.get("agent_id"),
        }
        for source in sources
    ]


def experience_sources(sources: list[dict]) -> list[dict]:
    fields = (
        "message_id",
        "conversation_id",
        "role_id",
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
    return [{field: source[field] for field in fields if field in source} for source in sources]


def entry_view(kind: str, payload: dict, full: bool) -> dict:
    common = ("id", "content", "time", "user_ids")
    data = {k: payload[k] for k in common if k in payload}
    if kind == "decision":
        data["user_labels"] = payload.get("user_labels", {})
        if full:
            data["source"] = decision_source(payload.get("source") or {})
        for key in ("history", "conflicts"):
            versions = payload.get(key, [])
            if versions:
                rendered = []
                for version in sorted(versions, key=time_key):
                    item = {k: version[k] for k in ("content", "time", "user_ids")}
                    if full:
                        item["source"] = decision_source(version.get("source") or {})
                    if key == "history":
                        item["reason"] = version.get("reason") or None
                        if full:
                            item["change_source"] = decision_source(
                                version.get("change_source") or {}
                            )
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
            data["card"] = {
                field: card.get(field)
                for field in (
                    "task_intent",
                    "problem",
                    "technical_context",
                    "failed_shape",
                    "principle",
                    "validation",
                )
            }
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
