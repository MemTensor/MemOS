"""定向修复：只修 S4 提交失败的那几条草稿，保留它们的身份与见证字段。

S4 按条目提交，失败的那几条带原因回到 S2。这里把原草稿和原因交给大模型，让它只改被
指出的问题：版本冲突、条目不在主题下这类存储问题说明内容本身没有问题，原样返回即可；
内容或见证有问题时才改 content / quote / card。身份字段（draft_id、kind、source_refs、
authors、origin 等）一律以原草稿为准，修复不改变草稿指向的那句话和那位成员。
"""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

from memos.project_memory.decision_prompts import REPAIR
from memos.project_memory.prompts import DRAFT_REPAIR
from memos.project_memory.types import EXTRACT_CARD_FIELDS

from . import gates, timeline, timeline_checks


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
            "## Rules\n" + timeline.CONTENT_RULE + "\nKeep the original quote.",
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
    if draft.get("kind") == "experience":
        before = draft.get("card") or {}
        after = repaired.get("card") or {}
        evidence_fields = (
            "task",
            "problem",
            "apply_conditions",
            "apply_steps",
            "validation",
            "signal",
            "status",
        )
        if quote != draft.get("quote") or any(
            before.get(k) != after.get(k) for k in evidence_fields
        ):
            # Explicit False also prevents S4's legacy fallback to a substring of the quote.
            after["validation_witnessed"] = False
        elif "validation_witnessed" in before:
            after["validation_witnessed"] = before["validation_witnessed"]
        repaired["card"] = after
    if draft.get("kind") == timeline.KIND:
        original = draft["content"]
        if quote != draft["quote"] or timeline_checks.invalid_content(repaired):
            return draft
        if content != original:
            judge = getattr(hub, "judge", None)
            if judge is None:
                return draft
            answers = judge(
                gates.TIMELINE_SCOPE,
                gates.timeline_state(
                    [repaired], {draft["draft_id"]: user_language_sample or original}
                ),
                gates.timeline_questions([repaired]),
            )
            if gates.drop_timeline(answers, repaired):
                return draft
    return repaired
