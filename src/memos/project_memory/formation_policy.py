"""Per-user Formation policy within a Space's published Topic snapshot."""

from __future__ import annotations

from typing import TYPE_CHECKING

from memos.project_dbs.evidence import source_records
from memos.project_memory import config

from .types import as_list


if TYPE_CHECKING:
    from collections.abc import Iterable


COLD_TOPICS = config.COLD_TOPICS
MATURE_TOPICS = config.MATURE_TOPICS


def participant_topic_counts(episodes: list[dict], topics: Iterable[dict]) -> dict[str, int]:
    """Count distinct visible Topics for the least established speaker of each Episode."""
    speakers = {}
    for ep in episodes:
        # S3 derives speakers from user messages. The staged view uses task
        # owners, including callers whose messages had other roles.
        users = set(ep.get("speaker_ids") or [])
        users.update(owner.get("user_id") for owner in (ep.get("task_owners") or {}).values())
        speakers[ep["id"]] = (users or {ep.get("user_id")}) - {None, ""}
    counts = dict.fromkeys((uid for users in speakers.values() for uid in users), 0)
    if not counts:
        return {}
    # Each Topic appears once in RecallIndex. Multiple conversations with the
    # same user on that Topic still represent a single participation.
    for topic in topics:
        members = {
            uid
            for source in source_records(topic)
            for uid in as_list(source.get("user_ids", source.get("user_id")))
            if uid in counts
        }
        for uid in members:
            counts[uid] += 1
    return {eid: min(counts[uid] for uid in users) for eid, users in speakers.items() if users}


def maturity(count: int | None) -> float:
    """Interpolate between cold and mature participation. Unknown owners keep the original policy."""
    if count is None or count >= MATURE_TOPICS:
        return 1.0
    return max(0, count - COLD_TOPICS) / (MATURE_TOPICS - COLD_TOPICS)


def episode_threshold(count: int | None, target: int) -> int:
    """Start at one, then grow from two to the Space's current volume target."""
    if count is None or target <= 1:
        return target
    if count < COLD_TOPICS:
        return 1
    return 2 + int((target - 2) * maturity(count))
