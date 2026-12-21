"""Timeline merge: a verified progress note is appended; timeline never edits or fences.

The same original statement extracted again under another draft id is one entry, so a retried
merge does not duplicate it. Entries are read and displayed in chat-time order.
"""

from __future__ import annotations

from memos.project_dbs.postgres_writer import stable_entry_id

from .add_evidence import statement_key
from .merge_common import _extend, _timeline_sources


def _timeline_refs(row: dict) -> tuple:
    """The original SourceRefs that identify one timeline statement across drafts."""
    return tuple(
        sorted(
            (
                str(ref.get("message_id")),
                ref.get("message_seq", row.get("message_seq")),
                ref.get("source_path"),
                ref.get("start"),
                ref.get("end"),
            )
            for ref in row.get("source_refs") or []
            if isinstance(ref, dict)
        )
    )


def prepare_timeline(
    topic: dict,
    episode: dict,
    draft: dict,
    touched: set[str] | None = None,
    *,
    decisions: list[dict],
) -> bool:
    """Only a Timeline draft can append progress. Never suppress an independent
    delivery just because its text contains a rule or shares a Decision's source."""
    text = statement_key(draft)
    if not text or any(statement_key(row) == text for row in decisions):
        return False
    refs = _timeline_refs(draft)
    previous = None
    for row in topic.get("timeline") or []:
        if row.get("derived_from"):
            continue
        if (
            refs
            and _timeline_refs(row) == refs
            and row.get("conversation_id") in (None, episode.get("conversation_id"))
        ):
            return False
        if row.get("episode_id") == episode["id"]:
            previous = row
    if previous and statement_key(previous) == text:
        return False
    item = {
        "id": stable_entry_id("timeline", f"{topic['id']}:{draft['draft_id']}"),
        "content": draft["content"],
        "episode_id": episode["id"],
        "conversation_id": episode.get("conversation_id"),
        "message_seq": draft.get("message_seq"),
        "time": draft["chat_time"],
        "user_ids": draft["authors"],
        "source_refs": draft["source_refs"],
        "sources": _timeline_sources(draft, episode),
    }
    topic["timeline"] = _extend(topic.get("timeline") or [], [item], "timeline")
    if touched is not None:
        touched.add(item["id"])
    return True
