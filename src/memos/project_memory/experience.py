"""Experience merging in Add (experience design, sections 3.2 and 5).

Evaluate exp.merge, check evidence with guard, update confidence and write with apply.
"""

from __future__ import annotations

import re

from typing import TYPE_CHECKING, Any, Protocol

from .decision_targets import at_or_after
from .prompts import EXP_MERGE
from .types import (
    EXP_ADD,
    EXP_CANDIDATE,
    EXP_CONFIRM,
    EXP_REFUTE,
    EXP_UPDATE,
    EXP_VERIFIED,
    MERGE_CARD_FIELDS,
    Episode,
    ExperienceCard,
    later,
    new_uuid,
    now_iso,
)


if TYPE_CHECKING:
    from .judge import ModelHub


class ExperienceStore(Protocol):
    """Destination for apply. Add supplies an in-memory draft during the merge."""

    def put_experience(self, card: ExperienceCard, expected_rev: int | None = None) -> None: ...


MAX_STEPS = 8  # Increased from five because merged cards often contain six to eight steps.
MAX_ANCHORS = 5
CONF_NEW, CONF_MAX, CONF_MIN = 0.5, 0.95, 0.1

_SECRET = re.compile(
    r"(sk-[A-Za-z0-9]{16,}|ghp_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|(?i:(?:api[_-]?key|token|secret|password)\s*[:=]\s*\S+))"
)


def redact(s: str | None) -> str | None:
    return _SECRET.sub("[REDACTED:secret]", s) if s else s


# Merge decisions and evidence checks


def merge_payload(
    card: ExperienceCard,
    cands: list[ExperienceCard],
    *,
    quote: str | None = None,
    context: dict | None = None,
) -> tuple[dict, list[dict]]:
    new = {
        "id": "new",
        "time": card.time,
        "status": card.exp_status,
        "signal": card.signal,
        **card.card(),
        **(context or {}).get(card.id, {}),
    }
    if (
        quote
        and card.exp_status == EXP_CANDIDATE
        and any(c.exp_status == EXP_CANDIDATE for c in cands)
    ):
        new["quote"] = quote
    olds = [
        {
            "id": c.id,
            "time": c.time,
            "status": c.exp_status,
            "signal": c.signal,
            "confidence": c.confidence,
            "version": c.version,
            **c.card(),
            **(context or {}).get(c.id, {}),
        }
        for c in cands
    ]
    return new, olds


def merge(
    hub: ModelHub,
    card: ExperienceCard,
    cands: list[ExperienceCard],
    *,
    context: dict | None = None,
    validation_error: str | None = None,
    full_rewrites: dict[str, str] | None = None,
    quote: str | None = None,
) -> list[dict[str, Any]]:
    import json

    new, olds = merge_payload(card, cands, quote=quote, context=context)
    if validation_error:
        new["validation_error"] = validation_error
    if full_rewrites:
        new["full_rewrites"] = full_rewrites
        new["validation_error"] = (
            f"{validation_error} For each target_id in full_rewrites, keep its listed action "
            "and rewrite the complete card. Only target_id and card are required for these edits."
        )
    return hub.write(
        "exp.merge",
        EXP_MERGE,
        None,
        {
            "{{new_card}}": json.dumps(new, ensure_ascii=False, indent=1),
            "{{candidates}}": json.dumps(olds, ensure_ascii=False, indent=1),
        },
    )


# A line/semicolon starts a list item. A space alone can also precede an operand.
# A dot between digits belongs to a decimal or version, never a step number.
_STEP_MARKER = re.compile(
    r"(?:(?P<boundary>^|[\r\n;；])[ \t]*|[ \t])(?P<number>\d+)(?:[.．](?!\d)|、)"
)


def steps(apply_steps: str | None) -> list[str]:
    if not apply_steps:
        return []
    markers = list(_STEP_MARKER.finditer(apply_steps))
    parts = []
    start = 0
    for index, marker in enumerate(markers):
        # Inline lists need a consecutive number and an action on the same line.
        # In "1. Divide by 2. 2. Round." only the second "2." starts a step.
        inline = marker["boundary"] is None
        if inline and (not start or marker["number"] != str(len(parts) + 2)):
            continue
        end = markers[index + 1].start() if index + 1 < len(markers) else len(apply_steps)
        body = apply_steps[marker.end() : end].lstrip(" \t")
        if not body.strip() or (inline and body.startswith(("\r", "\n"))):
            continue
        if part := apply_steps[start : marker.start()].strip(" \t\r\n；;。"):
            parts.append(part)
        start = marker.end()
    if tail := apply_steps[start:].strip(" \t\r\n；;。"):
        parts.append(tail)
    return parts or [apply_steps.strip()]


def guard(
    action: str,
    card: ExperienceCard,
    target: ExperienceCard | None,
    merged: dict[str, Any] | None,
    *,
    quote: str | None = None,
) -> tuple[str, str]:
    """Return the first matching action and reason. add_opposed represents (add, k)."""
    if action in (EXP_UPDATE, EXP_REFUTE, EXP_CONFIRM) and target is None:
        return EXP_ADD, "Unknown target_id. Save as a new candidate."
    if action == EXP_ADD and target is not None:
        # Only the model's explicit add + target_id denotes a possible contradiction.
        if target.exp_status != EXP_VERIFIED or card.has_evidence():
            return EXP_ADD, "Insufficient evidence for opposition. Save as a separate candidate."
        return "add_opposed", "Keep the unsupported opposing claim separate pending verification."
    # A quote shared with the batch only supports corrections between two candidates.
    candidate_correction = (
        target is not None
        and card.exp_status == target.exp_status == EXP_CANDIDATE
        and bool(quote and quote.strip())
    )
    if action == EXP_REFUTE and not card.has_evidence() and not candidate_correction:
        return EXP_ADD, "The new card lacks evidence for a refutation."
    if action in (EXP_UPDATE, EXP_REFUTE) and merged is not None:
        n = len(steps(merged.get("apply_steps")))
        if n > MAX_STEPS:
            # Enforce the step limit before writing so successive updates cannot grow
            # a card beyond the budget for later merges (T2, section 5.2).
            return (
                EXP_ADD,
                f"Merged card has {n} steps, exceeding {MAX_STEPS}. Save as a candidate.",
            )
    if (
        action == EXP_UPDATE
        and target is not None
        and merged is not None
        and target.exp_status == EXP_VERIFIED
        and (card.exp_status != EXP_VERIFIED or not card.has_evidence())
    ):
        # A weaker update may only add exceptions and failed attempts.
        for field in ("task", "problem", "apply_steps", "why", "validation"):
            value = merged.get(field)
            if value is None:
                continue
            prior = getattr(target, field)
            if field == "apply_steps":
                value, prior = steps(value), steps(prior)
            if value != prior:
                return EXP_ADD, "Keep an unverified revision of a verified conclusion separate."
    return action, ""


# Confidence and persistence


def _evidence(
    action: str, card: ExperienceCard, ep: Episode, injected: bool = True
) -> dict[str, Any]:
    last = ep.agents[-1] if ep.agents else (ep.messages[-1] if ep.messages else None)
    return {
        "type": "chat",
        "role": "assistant",
        "message_id": last.id if last else "",
        "chat_time": last.chat_time if last else card.time,
        "content": (last.text[:200] if last else ""),
        "conversation_id": ep.conversation_id,
        "segment_id": ep.id,
        "quality_score": card.quality_score,
        "signal": card.signal,
        "action": action,
        "injected": injected,  # Assume prior injection when unknown (section 5.3).
    }


def _clip(c: float) -> float:
    return round(max(0.0, min(CONF_MAX, c)), 4)


def revision_id(card: ExperienceCard) -> str:
    """Historical events are append-only, even when the content version stays the same."""
    ordinal = sum(not row.get("parent_revision_id") for row in card.history)
    return f"{card.id}@{ordinal}"


def _archive_version(
    store: ExperienceStore, k: ExperienceCard, reason: str, replaced_by: str
) -> None:
    """Archive the complete previous node and keep a compact reference in history."""
    snap = ExperienceCard.from_node(new_uuid(), {**k.to_props(), "user_name": k.space_id})
    snap.space_id = k.space_id
    snap.node_status = "archived"
    snap.merged_into = k.id
    snap_props_reason = {"reason": reason, "replaced_by": replaced_by}
    store.put_experience(snap)
    k.history.append(
        {
            "version": k.version,
            "revision_id": revision_id(k),
            "user_ids": list(k.author_ids),
            "confidence": k.confidence,
            "exp_status": k.exp_status,
            "source_count": len(k.sources),
            "signal": k.signal,
            "last_supported_at": k.last_supported_at,
            "memory": k.memory_text,
            "update_type": "duplicate",
            "archived_memory_id": snap.id,
            "created_at": now_iso(),
            **snap_props_reason,
        }
    )


def record_opposition(
    store: ExperienceStore, ep: Episode, card: ExperienceCard, target: ExperienceCard
) -> None:
    """Link each opposed target to the one pending card for this draft."""
    target.sources.append(
        {
            **_evidence(EXP_ADD, card, ep),
            "note": "A member proposed an opposing claim pending verification.",
            "opposed_by": card.id,
        }
    )
    store.put_experience(target, expected_rev=target.rev)


def _current_witness(target: ExperienceCard, incoming: dict) -> bool:
    """A late patch may supplement the method, but cannot replace a later validation."""
    if not at_or_after(incoming, {"chat_time": target.last_supported_at}):
        return False
    if incoming.get("message_seq") is None:
        return True
    return all(
        at_or_after(incoming, source)
        for source in target.sources
        if source.get("signal") in ("test", "build", "review", "user")
        and not source.get("opposed_by")
    )


def _sync_evidence(
    target: ExperienceCard, incoming: ExperienceCard, action: str, proposed: str | None
) -> None:
    """Keep the status, source and quoted result together, never mix two witnesses."""
    if action == EXP_REFUTE:
        # A failed run can invalidate the old solution without proving a replacement.
        if not incoming.has_evidence():
            target.exp_status, target.signal, target.validation = EXP_CANDIDATE, "none", None
            return
    elif incoming.exp_status != EXP_VERIFIED or not incoming.has_evidence():
        # A failure added to a boundary cannot confirm or invalidate the original solution.
        if target.exp_status != EXP_CANDIDATE and not target.has_evidence():
            target.exp_status, target.signal, target.validation = EXP_CANDIDATE, "none", None
        return
    elif (
        target.exp_status == EXP_VERIFIED
        and target.has_evidence()
        and (action == EXP_CONFIRM or proposed != incoming.validation)
    ):
        return
    target.exp_status = incoming.exp_status
    target.signal = incoming.signal
    target.validation = incoming.validation


def apply(
    store: ExperienceStore,
    ep: Episode,
    card: ExperienceCard,
    action: str,
    target: ExperienceCard | None,
    merged: dict[str, Any] | None,
    reason: str,
    *,
    message_seq: int | None = None,
) -> dict[str, Any]:
    author = ep.members[0].user_id if ep.members else ""
    card.space_id, card.time = (
        ep.space_id,
        card.time or (ep.messages[-1].chat_time if ep.messages else now_iso()),
    )
    card.session_id = card.session_id or ep.conversation_id
    card.user_id = card.user_id or author
    card.author_ids = card.author_ids or [author]
    for topic_id in ep.topic_ids:
        if topic_id not in card.topic_ids:
            card.topic_ids.append(topic_id)
    signaled = card.has_evidence()

    if action in (EXP_ADD, "add_opposed"):
        card.confidence = CONF_NEW
        if action == "add_opposed" or not signaled:
            card.exp_status = EXP_CANDIDATE
        card.last_supported_at = card.time if signaled else ""
        card.sources = [_evidence(EXP_ADD, card, ep)]
        out = {
            "op": action,
            "id": card.id,
            "task_intent": card.task,
            "confidence": card.confidence,
            "reason": reason,
        }
        if action == "add_opposed" and target is not None:
            record_opposition(store, ep, card, target)
            out["opposes"] = target.id
        store.put_experience(card)
        return out

    assert target is not None
    k = target
    seen_conv = {s.get("conversation_id") for s in k.sources}
    ev = _evidence(action, card, ep)
    if message_seq is not None:
        ev["message_seq"] = message_seq
    before = k.confidence
    if action in (EXP_CONFIRM, EXP_UPDATE, EXP_REFUTE):
        # Snapshot the *previous* witnesses and effective time, before adding the new one.
        _archive_version(store, k, reason, ev["message_id"])
    # Confirmations, updates and refutations add members and keep the latest time.
    k.time = later(k.time, card.time)
    for a in card.author_ids:
        if a and a not in k.author_ids:
            k.author_ids.append(a)

    if action == EXP_CONFIRM:
        if not (ev["injected"] and not signaled) and ep.conversation_id not in seen_conv:
            k.confidence = _clip(k.confidence + 0.05)
    elif action in (EXP_UPDATE, EXP_REFUTE):
        for f in MERGE_CARD_FIELDS:
            if f != "validation" and merged and f in merged and merged[f] is not None:
                setattr(k, f, merged[f])
        k.version += 1
        k.confidence = _clip(k.confidence + (0.10 if action == EXP_UPDATE else -0.20))

    if _current_witness(k, ev):
        _sync_evidence(k, card, action, (merged or {}).get("validation"))
        if action in (EXP_UPDATE, EXP_REFUTE) or (action == EXP_CONFIRM and signaled):
            k.last_supported_at = card.time
    if k.confidence < CONF_MIN:
        k.node_status = "archived"
    k.sources.append(ev)
    for topic_id in ep.topic_ids:
        if topic_id not in k.topic_ids:
            k.topic_ids.append(topic_id)
    store.put_experience(k, expected_rev=target.rev)
    return {
        "op": action,
        "id": k.id,
        "task_intent": k.task,
        "confidence": k.confidence,
        "delta": round(k.confidence - before, 4),
        "version": k.version,
        "reason": reason,
    }
