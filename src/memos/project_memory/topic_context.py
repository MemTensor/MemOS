"""Short, Space-scoped evidence for S4. Never use topic membership as a write version."""

from __future__ import annotations

import os

from typing import Any

from .types import time_key


def _number(name: str, default: int, minimum: int = 1, maximum: int | None = None) -> int:
    key = "PROJECT_MEMORY_ADD_S4_" + name
    try:
        n = int(os.getenv(key) or default)
    except ValueError as exc:
        raise ValueError(f"Invalid number for {key}") from exc
    if n < minimum or (maximum is not None and n > maximum):
        raise ValueError(f"Invalid range for {key}")
    return n


def invalid_action_retries() -> int:
    return _number("INVALID_ACTION_RETRIES", 1, 0)


def _recent_limit() -> int:
    return _number("TOPIC_TIMELINE_LIMIT", 0, 0, 5)


def topic_cards(topics: dict[str, dict], topic_ids: list[str]) -> list[dict]:
    """A row can be shared. Supply each of its Topics once, never sibling rows."""
    summary = _number("TOPIC_SUMMARY_CHARS", 240)
    width = _number("TOPIC_TIMELINE_CHARS", 80)
    limit = _recent_limit()
    cards = []
    for key in dict.fromkeys(topic_ids):
        topic = topics.get(key)
        if not topic:
            continue
        card = {
            "id": key,
            "title": (topic.get("topic_name") or "")[: _number("TOPIC_TITLE_CHARS", 120)],
            "summary": (topic.get("topic_summary") or "")[:summary],
        }
        if limit and topic.get("timeline"):
            recent = sorted(
                topic["timeline"],
                key=lambda row: time_key(row.get("chat_time") or row.get("time")),
                reverse=True,
            )
            card["timeline"] = [r["content"][:width] for r in recent if r.get("content")][:limit]
        cards.append(card)
    return cards


def topic_headers(cur: Any, space: str, ids: set[str]) -> dict[str, dict]:
    """One batched lookup in the candidate snapshot, including cross-Topic hits."""
    if not ids:
        return {}
    cur.execute(
        "SELECT id,topic_name,topic_summary FROM topics WHERE space_id=%s AND id=ANY(%s)",
        (space, sorted(ids)),
    )
    topics = {row["id"]: dict(row) for row in cur.fetchall()}
    limit = _recent_limit()
    if limit and topics:
        cur.execute(
            """SELECT t.id, x.content, x.chat_time FROM topics t
            CROSS JOIN LATERAL (
              SELECT content, chat_time FROM project_entries e
              WHERE e.space_id=t.space_id AND e.entry_type='timeline' AND e.status=0
              AND e.topic_ids @> ARRAY[t.id] ORDER BY e.chat_time DESC, e.id LIMIT %s
            ) x WHERE t.space_id=%s AND t.id=ANY(%s)""",
            (limit, space, sorted(topics)),
        )
        for r in cur.fetchall():
            topics[r["id"]].setdefault("timeline", []).append(dict(r))
    return topics


def enrich_decisions(
    cur: Any, space: str, assignments: list[dict], rows: dict, prior: list[dict]
) -> None:
    """Use the source Episode even when S3 has not assigned a Topic yet."""
    episodes = {ep["id"]: ep for a in assignments for ep in a["episodes"]}
    topics = {a["topic"]["id"]: a["topic"] for a in assignments if not a.get("topicless")}
    missing = {
        tid for row in [*rows.values(), *prior] for tid in row.get("topic_ids") or []
    } - topics.keys()
    topics.update(topic_headers(cur, space, missing))
    for row in rows.values():
        episode = episodes.get(row.get("episode_id"), {})
        if summary := episode.get("episode_summary"):
            row["episode_summary"] = summary[: _number("TOPIC_SUMMARY_CHARS", 240)]
    for row in [*rows.values(), *prior]:
        if cards := topic_cards(topics, row.get("topic_ids") or []):
            row["topics"] = cards
