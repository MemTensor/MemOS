"""Quoted Decision evidence and the order of proposals and member statements."""

from __future__ import annotations

import re

from .types import time_key


def clean_subject(value: object) -> str | None:
    if isinstance(value, str) and "\x00" not in value:
        return " ".join(value.split()) or None
    return None


def decision_subject(row: dict) -> str | None:
    """Drafts and projected statements are flat. Pending writes keep subject in extra."""
    return clean_subject(row.get("subject") or (row.get("extra") or {}).get("subject"))


def decision_text(row: dict) -> str:
    """Use the same input for status recall and indexing without rewriting content."""
    content = row.get("content") or ""
    subject = decision_subject(row)
    return f"{subject}\n{content}" if subject and content else content


def speaker_role(member: dict, name: str) -> str | None:
    """A role declared in a speaker header is context, never proof of authority."""
    if role := member.get("author_role"):
        return role if isinstance(role, str) else None
    # Require the actual member name at the start, not a third party in quoted prose.
    header = re.match(
        rf"^(?:\[[^\]\n]{{1,64}}\]\s*)?{re.escape(name)}\s*\(([^()\r\n]{{1,64}})\)",
        member.get("content") or "",
    )
    return header.group(1).strip() if header else None


def assistant_precedes(proposal: dict, member: dict, *, in_history: bool = False) -> bool:
    """Extraction can use an ordered prefix. Stored witnesses require conversation sequence."""
    first, last = proposal.get("message_seq"), member.get("message_seq")
    ordered = first < last if first is not None and last is not None else in_history
    return (
        ordered
        and proposal["role"] in {"assistant", "agent"}
        and proposal["message_id"] != member["message_id"]
        and proposal.get("conversation_key") == member.get("conversation_key")
        and time_key(proposal["chat_time"]) <= time_key(member["chat_time"])
        and time_key(proposal.get("accept_time")) <= time_key(member.get("accept_time"))
    )


def member_support(
    earlier: dict, primary: dict, ref: dict, episode_id: str | None, conversation_id: str | None
) -> dict | None:
    """Resolve an earlier member quote without transferring authorship to that member."""
    author = earlier.get("role_id") or earlier.get("origin_user_id") or earlier.get("user_id")
    text = earlier.get("content") or ""
    seq, final_seq = earlier.get("message_seq"), primary.get("message_seq")
    if (
        not author
        or not episode_id
        or earlier["role"] not in {"user", "member"}
        or str(earlier["message_id"]) != ref.get("message_id")
        or earlier["message_id"] == primary["message_id"]
        or earlier.get("conversation_key") != primary.get("conversation_key")
        or (seq is not None and final_seq is not None and seq >= final_seq)
        or time_key(earlier["chat_time"]) > time_key(primary["chat_time"])
        or ref.get("source_path") != "/content"
        or not 0 <= ref["start"] < ref["end"] <= len(text)
    ):
        return None
    name = earlier.get("role_name") or str(author)
    return {
        "type": "supporting",
        "message_id": str(earlier["message_id"]),
        "episode_id": episode_id,
        "conversation_id": conversation_id,
        "user_ids": [str(author)],
        "author_name": name,
        "author_role": speaker_role(earlier, name),
        "quote": text[ref["start"] : ref["end"]],
        "ref": ref,
    }


def supporting_quotes(row: dict) -> list[dict]:
    """Project verified member quotes without internal source coordinates."""
    if "extra" in row:
        sources = [s for s in row["extra"].get("sources") or [] if s.get("type") == "supporting"]
    else:
        sources = row.get("supporting_sources") or []
    return [{k: s[k] for k in ("message_id", "author_name", "quote")} for s in sources]
