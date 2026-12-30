"""Regenerate unsupported decisions from a member statement or omit them."""

from __future__ import annotations

from typing import TYPE_CHECKING

from memos.project_memory import config
from memos.project_memory.add_limits import LIMITS, count_units
from memos.project_memory.decision_prompts import QUOTE_REVIEW
from memos.project_memory.judge import ModelError, log_model_issue, to_json_text

from . import soft
from .common import copies_quote, draft_id, relative_paths


if TYPE_CHECKING:
    from memos.project_memory.judge import ModelHub


SCOPE = "episode.review.decision"
_CORRECTION = "Regenerate missing or unsupported rules from the quote only."


def _candidate(draft: dict, number: int) -> dict:
    # Never supply the unsupported inference, another speaker's reply or tool output.
    ref = draft["source_refs"][0]
    text = draft["message_text"]
    width = config.DECISION_REVIEW_CONTEXT_CHARS
    return {
        "id": number,
        "quote": draft["quote"],
        "before": text[max(0, ref["start"] - width) : ref["start"]],
        "after": text[ref["end"] : ref["end"] + width],
    }


def _review(
    hub: ModelHub, batch: list[dict], rejected: dict[int, str], remaining: dict[int, int]
) -> dict[int, str | None]:
    """A negative verdict is final. Missing or unsupported rewrites get another try."""
    resolved: dict[int, str | None] = {}
    for attempt in range(1, config.EXTRACTION_ATTEMPTS):
        pending = {
            item["id"]: item
            for item in batch
            if item["id"] not in resolved and remaining[item["id"]] >= attempt
        }
        if not pending:
            break
        prompt = (
            QUOTE_REVIEW
            if attempt == 1
            else QUOTE_REVIEW.replace("[user]", _CORRECTION + "\n[user]")
        )
        try:
            result = hub.write(SCOPE, prompt, {"candidates": list(pending.values())})
        except ModelError as exc:
            log_model_issue(
                SCOPE,
                "review_failed",
                action="retry" if any(remaining[key] > attempt for key in pending) else "skip",
                attempt=attempt,
                error=exc,
                count=len(pending),
            )
            continue
        reviews = result.get("reviews") if isinstance(result, dict) else None
        if not isinstance(reviews, list):
            continue
        by_id: dict[int, list[dict]] = {}
        for review in reviews:
            key = review.get("id") if isinstance(review, dict) else None
            if type(key) is int and key in pending:
                by_id.setdefault(key, []).append(review)
        for key, replies in by_id.items():
            if len(replies) != 1:
                continue
            reply = replies[0]
            if reply.get("standalone") is False:
                resolved[key] = None
                continue
            content = reply.get("content")
            if reply.get("standalone") is not True or not isinstance(content, str):
                continue
            text = content.strip()
            quote = pending[key]["quote"]
            if (
                text
                and "\x00" not in text
                and not copies_quote(text, quote)
                and relative_paths(text) != rejected[key]
                and count_units(text) <= LIMITS.decision
                and not soft.unsupported_values(text, quote, space_decision=True)
            ):
                resolved[key] = relative_paths(text)
    return resolved


def review_quotes(hub: ModelHub, drafts: list[dict], notes: list[dict], budget: int) -> list[dict]:
    """Batch pending quotes across completed windows, including restored checkpoints."""
    pending = {
        n["draft_id"]: config.EXTRACTION_ATTEMPTS - n.get("extraction_attempts", 1)
        for n in notes
        if n["reason"] == "decision_quote_pending"
    }
    if not pending:
        return drafts
    candidates = {d["draft_id"]: d for d in drafts if d["draft_id"] in pending}
    rejected = {i: draft["content"] for i, draft in enumerate(candidates.values(), 1)}
    remaining = {i: pending[key] for i, key in enumerate(candidates, 1)}
    verdicts = {}
    batch = []
    size = 0
    for number, draft in enumerate(candidates.values(), 1):
        item = _candidate(draft, number)
        # Count the request envelope as well. Never truncate away a condition or
        # negation to make an otherwise oversized quote look self-contained.
        length = len(to_json_text({"candidates": [item]}))
        if length > budget:
            log_model_issue(SCOPE, "input_budget", action="skip", count=1)
            continue
        if batch and size + length > budget:
            verdicts.update(_review(hub, batch, rejected, remaining))
            batch = []
            size = 0
        batch.append(item)
        size += length
    if batch:
        verdicts.update(_review(hub, batch, rejected, remaining))

    reasons = {}
    regenerated = {}
    for i, (key, draft) in enumerate(candidates.items(), 1):
        if i not in verdicts:
            continue
        content = verdicts[i]
        if content is None:
            reasons[key] = "not_a_decision_statement"
        else:
            new_id = draft_id(
                draft["episode_id"],
                "decision",
                draft["source_refs"][0],
                content,
                draft.get("subject"),
            )
            regenerated[key] = {**draft, "draft_id": new_id, "content": content}
            reasons[key] = "decision_regenerated"

    for i, note in enumerate(notes):
        if note["reason"] == "decision_quote_pending":
            key = note["draft_id"]
            notes[i] = {**note, "reason": reasons.get(key, "decision_review_failed")}
            if key in regenerated:
                notes[i]["draft_id"] = regenerated[key]["draft_id"]

    # A rewrite can match an already verified rule. Prefer the original
    # evidence, including earlier member sources the reviewer never saw.
    kept = {}
    for draft in drafts:
        key = draft["draft_id"]
        if key not in pending:
            kept[key] = draft
        elif key in regenerated:
            replacement = regenerated[key]
            kept.setdefault(replacement["draft_id"], replacement)
    return list(kept.values())
