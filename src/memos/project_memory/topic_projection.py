"""Project committed topic and entry rows into the public read format."""

from datetime import datetime
from typing import Any

from memos.project_dbs.evidence import source_records

from .add_entry_fields import experience_retired, experience_status
from .add_evidence import timeline_order
from .add_layout import experience_card
from .decision_evidence import decision_subject
from .index import Decision, Entry, Experience, Topic
from .types import time_key


def _iso(value: Any) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value or "")


def _statement(item: dict) -> dict:
    return {
        "content": item.get("content") or "",
        "time": _iso(item.get("time")),
        # Confirmed decisions can keep multiple sources after archival.
        "sources": source_records(item) or source_records(item, "source"),
        "user_ids": list(item.get("user_ids") or []),
    }


def _decision_statement(item: dict) -> dict:
    return {"id": item.get("id"), "subject": decision_subject(item), **_statement(item)}


def _decision_order(item: dict) -> tuple:
    """Decisions with open conflicts first, then more members, then the newest."""
    return (
        not item.get("conflicts"),
        -len(item.get("user_ids") or []),
        -time_key(item.get("time")),
    )


def _experience_order(item: dict) -> tuple:
    """Verified experiences first, then higher confidence, then the newest."""
    return (
        experience_status(item) != "verified",
        -float(item.get("confidence") or 0),
        -time_key(item.get("time")),
    )


def entry_snapshot(kind: str, item: dict) -> Entry | None:
    """Project a single entry with or without a Topic, keeping its own evidence."""
    if kind == "decision":
        return Decision.model_validate(
            {
                **_decision_statement(item),
                "update_time": item.get("update_time"),
                "user_labels": item.get("user_labels") or {},
                "history": [
                    {
                        **_decision_statement(h),
                        "reason": h.get("reason"),
                        "conflicts": [_decision_statement(c) for c in h.get("conflicts") or []],
                        "change_sources": source_records(h, "change_source")
                        or source_records(h, "change_sources"),
                    }
                    for h in item.get("history") or []
                ],
                "conflicts": [_decision_statement(c) for c in item.get("conflicts") or []],
            }
        )
    if kind == "experience":
        if experience_retired(item):
            return None
        card = experience_card(item)
        return Experience.model_validate(
            {
                "id": item["id"],
                "content": card.summary(),
                "time": _iso(item.get("time")),
                "user_ids": list(item.get("user_ids") or []),
                "task_intent": card.task,
                "exp_status": experience_status(item),
                "confidence": item.get("confidence"),
                "card": card.model_dump(),
                "version": item.get("version"),
                "sources": source_records(item),
            }
        )
    return Entry(id=item["id"], **_statement(item)) if item.get("id") else None


def topic_snapshot(row: dict) -> Topic:
    """The public Topic view of a committed topic, with entries in detail order."""
    decisions = [
        entry_snapshot("decision", item)
        for item in sorted(row["decisions"] or [], key=_decision_order)
    ]
    experiences = [
        projected
        for item in sorted(row["experiences"] or [], key=_experience_order)
        if (projected := entry_snapshot("experience", item)) is not None
    ]
    timeline = [
        projected
        for item in sorted(row["timeline"] or [], key=timeline_order)
        if (projected := entry_snapshot("timeline", item)) is not None
    ]
    return Topic.model_validate(
        {
            "id": row["id"],
            "topic_name": row["topic_name"],
            "topic_summary": row["topic_summary"] or "",
            "topic_description": row["topic_description"] or "",
            "create_time": _iso(row["create_time"]),
            "update_time": _iso(row["update_time"]),
            "sources": row["sources"] or [],
            "decisions": decisions,
            "experiences": experiences,
            "timeline": timeline,
        }
    )
