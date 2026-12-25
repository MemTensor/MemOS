"""Small, independently replayable S4 operations against one experience."""

from __future__ import annotations

from typing import TYPE_CHECKING

from . import experience, experience_history
from .types import EXP_CONFIRM, EXP_REFUTE, EXP_UPDATE


if TYPE_CHECKING:
    from .types import ExperienceCard


MODIFICATIONS = {EXP_UPDATE, EXP_REFUTE}
_SUBJECT = ("task", "problem", "apply_steps", "apply_conditions")


def operation(target: ExperienceCard, action: str, merged: dict | None, reply: dict) -> dict:
    """Store only changed values. Model output includes a complete, potentially stale card."""
    old = target.card()
    patch = {k: v for k, v in (merged or {}).items() if v != old.get(k)}
    fields = reply.get("confirmed_fields") or _SUBJECT
    return {
        "action": action,
        "target_id": target.id,
        "expected_version": target.version,
        "target_revision_id": reply.get("target_revision_id"),
        "before": {k: old.get(k) for k in (*fields, *patch)},
        "patch": patch,
        "reason": reply["reason"],
    }


def still_applies(edit: dict, target: ExperienceCard) -> bool:
    """Rechecking a patch is only legal after the version conflict has been counted."""
    return all(getattr(target, field) == value for field, value in edit["before"].items())


def reuse(
    edit: dict, incoming: ExperienceCard, target: ExperienceCard, quote: str | None
) -> dict | None:
    """A new model call is needed only when the target or evidence guard changed."""
    target = experience_history.select(target, edit.get("target_revision_id"))
    if not target or not still_applies(edit, target):
        return None
    action = edit["action"]
    merged = edit["patch"]
    if experience.guard(action, incoming, target, merged, quote=quote)[0] != action:
        return None
    reply = {
        "action": action,
        "target_id": target.id,
        "target_revision_id": edit.get("target_revision_id"),
        "card": merged,
        "reason": edit["reason"],
    }
    if scope := edit.get("split_topics"):
        if not set(scope).issubset(target.topic_ids):
            return None
        reply["split_topics"] = scope
    if action == EXP_CONFIRM:
        reply["confirmed_fields"] = list(edit["before"])
    return reply
