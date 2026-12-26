"""Repair only drafts rejected during S4, retaining identity and evidence references.

S4 commits entries individually and sends failures back to S2 with their reasons.
Storage failures such as version or Topic membership conflicts leave the draft intact.
Correct content, quote or card only for reported content or evidence issues. Preserve
draft_id, kind, source_refs, authors and origin so the source and speaker stay fixed.
"""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

from memos.project_memory.decision_prompts import REPAIR
from memos.project_memory.prompts import DRAFT_REPAIR
from memos.project_memory.types import EXTRACT_CARD_FIELDS

from . import timeline, timeline_checks, timeline_values


if TYPE_CHECKING:
    from memos.project_memory.judge import ModelHub


# Fields the model may rewrite; everything else stays as extracted.
_EDITABLE = (
    "content",
    "quote",
    "reason_quote",
    "category",
    "card",
    "citations",
    "key_values",
    "current_state_clues",
)


def repair_draft(
    hub: ModelHub | None, draft: dict, reason: str, *, user_language_sample: str = ""
) -> dict:
    """One draft with the problem behind `reason` fixed; the draft itself when it cannot be."""
    if hub is None:
        return draft
    prompt = REPAIR if draft.get("kind") == "decision" else DRAFT_REPAIR
    inputs = {"draft": draft, "reason": reason}
    if prompt == DRAFT_REPAIR and user_language_sample:
        inputs["user_language_sample"] = user_language_sample
    if draft.get("kind") == timeline.KIND:
        prompt = prompt.replace(
            "## Rules",
            "## Rules\n"
            + timeline.CONTENT_RULE
            + "\nKeep the original quote. For changed content set draft.verified_change to true only if the quote establishes the actual change, scope and milestone and the prose matches the user language sample or original language. Otherwise return the original.",
        )
    reply = hub.write("draft.repair", prompt, inputs)
    fixed = reply.get("draft") if isinstance(reply, dict) else None
    if not isinstance(fixed, dict):
        return draft
    repaired = deepcopy(draft)
    for key in _EDITABLE:
        if key not in fixed or (draft.get("kind") == "experience" and key == "reason_quote"):
            continue
        value = fixed[key]
        if key == "card":
            if not isinstance(value, dict):
                continue
            if draft.get("kind") == "experience":
                value = {field: value[field] for field in EXTRACT_CARD_FIELDS if field in value}
        if key == "citations" and not isinstance(value, list):
            continue
        repaired[key] = value
    content = repaired.get("content")
    quote = repaired.get("quote")
    if not isinstance(content, str) or not content.strip():
        return draft
    if not isinstance(quote, str) or not quote.strip():
        return draft
    if draft.get("kind") == timeline.KIND:
        original = draft["content"]
        if quote != draft["quote"] or timeline_checks.invalid_content(repaired):
            return draft
        if content != original and (
            fixed.get("verified_change") is not True
            or not timeline_values.supported_repair(content, quote, original)
        ):
            return draft
    return repaired
