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


def prompt(limits: dict[str, str]) -> str:
    template = EXTRACT_PARTIAL if decision_partial_enabled() else EXTRACT
    return template.replace("{decision_limit}", limits.get(f"{LIMIT}_limit", ""))
