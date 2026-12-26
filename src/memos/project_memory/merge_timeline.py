"""Build append-only Timeline entries. The stable per-Topic ID makes retries idempotent."""

from __future__ import annotations

from memos.project_dbs.postgres_writer import stable_entry_id

from .merge_common import _timeline_sources


def prepare_timeline(topic_id: str, episode: dict, draft: dict) -> dict:
    """Distinct events can share a quote, a decision's wording or a report time."""
    return {
        "id": stable_entry_id("timeline", f"{topic_id}:{draft['draft_id']}"),
        "content": draft["content"],
        "episode_id": episode["id"],
        "conversation_id": episode.get("conversation_id"),
        "message_seq": draft.get("message_seq"),
        "time": draft["chat_time"],
        "user_ids": draft["authors"],
        "source_refs": draft["source_refs"],
        "sources": _timeline_sources(draft, episode),
    }
