"""Extract Space-level decisions with optional partial replacement.

Exclude personal preferences and questions during extraction and verify quotes and
sources after generation.
"""

from __future__ import annotations

from memos.project_memory._input_language import INPUT_TERMS
from memos.project_memory.config import decision_partial_enabled
from memos.project_memory.decision_prompts import EXTRACT, EXTRACT_PARTIAL


KIND = "decision"
SCOPE = "episode.extract.decision"
LABEL = "decision (team practice established by a member)"
LIMIT = "decision"

# Keep the stored category vocabulary compatible with the legacy reader.
_CATEGORY = INPUT_TERMS["stored_categories"]


def expand_rules(groups: list) -> list:
    """Flatten per-message rules before independent source and value checks.

    Old flat results can still be replayed. Nested data cannot change the kind or
    move a quote to a different message. Malformed drafts go through normal validation.
    """
    drafts = []
    for group in groups:
        if not isinstance(group, dict) or group.get("kind") != KIND or "rules" not in group:
            drafts.append(group)
            continue
        rules = group["rules"]
        if not isinstance(rules, list) or not rules:
            drafts.append({})
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                drafts.append({})
                continue
            draft = {**rule, "message_id": group.get("message_id"), "kind": KIND}
            # Some responses put context beside a single rule. Its references
            # still go through the ordinary source and chronology checks.
            if len(rules) == 1 and "context" in group:
                draft.setdefault("context", group["context"])
            category = draft.get("category")
            if isinstance(category, str):
                draft["category"] = _CATEGORY.get(category, category)
            drafts.append(draft)
    return drafts


def filter_rules(clauses: object, rules: list) -> tuple[list[dict], list[dict]]:
    """Keep only rules tied to one decision clause in the same message.

    Return rejection reasons separately from evidence validation. A skipped
    execution step does not need correction by the model.
    """

    def key(value: object) -> str | None:
        if type(value) is int or (type(value) is str and value.isascii() and value.isdigit()):
            return str(value)
        return None

    by_id: dict[str, list[dict]] = {}
    if isinstance(clauses, list):
        for clause in clauses:
            if isinstance(clause, dict) and (cid := key(clause.get("id"))) is not None:
                by_id.setdefault(cid, []).append(clause)

    kept, rejected = [], []
    for index, rule in enumerate(rules):
        cid = key(rule.get("clause_id")) if isinstance(rule, dict) else None
        mid = rule.get("message_id") if isinstance(rule, dict) else None
        matches = by_id.get(cid, []) if cid is not None else []
        # Some models restart numbering for each message in the window.
        same = [clause for clause in matches if mid and clause.get("message_id") == mid]
        if cid is None:
            reason = "bad_id"
        elif not matches:
            reason = "unlinked"
        elif not same:
            reason = "other_message"
        elif len(same) > 1:
            reason = "duplicate"
        elif same[0].get("intent") == "decision":
            kept.append(rule)
            continue
        elif same[0].get("intent") in ("execution", "other"):
            reason = same[0]["intent"]
        else:
            reason = "unknown_intent"
        rejected.append({"rule_index": index, "reason": reason})
    return kept, rejected


def prompt(limits: dict[str, str]) -> str:
    template = EXTRACT_PARTIAL if decision_partial_enabled() else EXTRACT
    return template.replace("{decision_limit}", limits.get(f"{LIMIT}_limit", ""))
