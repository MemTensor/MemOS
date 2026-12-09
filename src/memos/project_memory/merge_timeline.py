"""Timeline merge: a verified progress note is appended; timeline never edits or fences.

The same original statement extracted again under another draft id is one entry, so a retried
merge does not duplicate it. Entries are read and displayed in chat-time order.
"""

from __future__ import annotations

from memos.project_dbs.postgres_writer import stable_entry_id

from .merge_common import _extend, _timeline_sources, normalized_text


def _timeline_refs(row: dict) -> tuple:
    """The original SourceRefs that identify one timeline statement across drafts."""
    return tuple(
        sorted(
            (str(ref.get("message_id")), ref.get("source_path"), ref.get("start"), ref.get("end"))
            for ref in row.get("source_refs") or []
            if isinstance(ref, dict)
        )
    )


def _covered_by_progress(topic: dict, draft: dict, episode_id: str) -> bool:
    """The Episode's own decision change already states this report: one event, one entry."""
    text = normalized_text(draft.get("content"))
    if not text:
        return False
    for row in topic.get("timeline") or []:
        if not row.get("derived_from") or row.get("episode_id") != episode_id:
            continue
        derived = normalized_text(row.get("derived_content"))
        if derived and (derived in text or text in derived):
            return True
    return False


def prepare_timeline(
    topic: dict, episode: dict, draft: dict, touched: set[str] | None = None
) -> bool:
    """Append one timeline draft to `topic`; False when the same statement is already there.

    A draft repeating a decision change of the same Episode is that change's progress entry,
    which the decision merge already wrote (`derived_from`); it is not appended twice.
    `touched` receives the id of the appended entry, for the entry-level retry."""
    if _covered_by_progress(topic, draft, episode["id"]):
        return False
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
