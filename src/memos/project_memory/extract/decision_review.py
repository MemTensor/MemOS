"""Admit a fallback quote only if it states a decision independently."""

from __future__ import annotations

from typing import TYPE_CHECKING

from memos.project_memory.decision_prompts import QUOTE_REVIEW
from memos.project_memory.judge import ModelError, log_model_issue, to_json_text


if TYPE_CHECKING:
    from memos.project_memory.judge import ModelHub


SCOPE = "episode.review.decision"


def _candidate(draft: dict, number: int) -> dict:
    # Never supply the unsupported inference, another speaker's reply or tool output.
    ref = draft["source_refs"][0]
    text = draft["message_text"]
    return {
        "id": number,
        "quote": draft["quote"],
        "before": text[max(0, ref["start"] - 120) : ref["start"]],
        "after": text[ref["end"] : ref["end"] + 120],
    }


def _review(hub: ModelHub, batch: list[dict]) -> dict[int, bool]:
    try:
        result = hub.write(SCOPE, QUOTE_REVIEW, {"candidates": batch})
        reviews = result.get("reviews") if isinstance(result, dict) else None
        pending = {item["id"] for item in batch}
        if not isinstance(reviews, list) or len(reviews) != len(pending):
            raise ModelError("Missing decision quote reviews")
        verdicts = {}
        for review in reviews:
            key = review.get("id") if isinstance(review, dict) else None
            if (
                type(key) is not int
                or key not in pending
                or type(review.get("standalone")) is not bool
            ):
                raise ModelError("Invalid decision quote review")
            pending.remove(key)
            verdicts[key] = review["standalone"]
        return verdicts
    except ModelError as exc:
        # Unverified text must not reach S4. Keep unrelated drafts and do not retry S2.
        log_model_issue(SCOPE, "review_failed", action="skip", error=exc, count=len(batch))
        return {}


def review_quotes(hub: ModelHub, drafts: list[dict], notes: list[dict], budget: int) -> list[dict]:
    """Batch pending quotes across completed windows, including restored checkpoints."""
    pending = {n["draft_id"] for n in notes if n["reason"] == "decision_quote_pending"}
    if not pending:
        return drafts
    candidates = {d["draft_id"]: d for d in drafts if d["draft_id"] in pending}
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
            verdicts.update(_review(hub, batch))
            batch = []
            size = 0
        batch.append(item)
        size += length
    if batch:
        verdicts.update(_review(hub, batch))

    results = {key: verdicts.get(i) for i, key in enumerate(candidates, 1)}
    reasons = {
        True: "content_replaced_by_quote",
        False: "not_a_decision_statement",
        None: "decision_review_failed",
    }
    for i, note in enumerate(notes):
        if note["reason"] == "decision_quote_pending":
            notes[i] = {**note, "reason": reasons[results.get(note["draft_id"])]}
    return [d for d in drafts if d["draft_id"] not in pending or results[d["draft_id"]]]
