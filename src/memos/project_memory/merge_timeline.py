"""Timeline merge: a verified progress note is appended; timeline never edits or fences.

The same original statement extracted again under another draft id is one entry, so a retried
merge does not duplicate it. Entries are read and displayed in chat-time order.
"""

from __future__ import annotations

from memos.project_dbs.postgres_writer import stable_entry_id

from .merge_common import _extend, _timeline_sources


def _timeline_refs(row: dict) -> tuple:
    """The original SourceRefs that identify one timeline statement across drafts."""
    return tuple(
        sorted(
            (str(ref.get("message_id")), ref.get("source_path"), ref.get("start"), ref.get("end"))
            for ref in row.get("source_refs") or []
            if isinstance(ref, dict)
        )
    )


def prepare_timeline(
    topic: dict, episode: dict, draft: dict, touched: set[str] | None = None
) -> bool:
    """Append one timeline draft to `topic`; False when the same statement is already there.

    `touched` receives the id of the appended entry, for the entry-level retry."""
    refs = _timeline_refs(draft)
    if refs and any(_timeline_refs(row) == refs for row in topic.get("timeline") or []):
        return False
    item = {
        "id": stable_entry_id("timeline", f"{topic['id']}:{draft['draft_id']}"),
        "content": draft["content"],
        "episode_id": episode["id"],
        "time": draft["chat_time"],
        "user_ids": draft["authors"],
        "source_refs": draft["source_refs"],
        "sources": _timeline_sources(draft, episode),
    }
    topic["timeline"] = _extend(topic.get("timeline") or [], [item], "timeline")
    if touched is not None:
        touched.add(item["id"])
    return True
