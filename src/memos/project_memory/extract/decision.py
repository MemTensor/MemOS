"""decision 抽取：提示词与输出字段。

使用空间级 Decision 提示词，按配置启用局部替代。
抽取时一并排除个人偏好和提问，生成后由代码核对引文和来源。
"""

from __future__ import annotations

from memos.project_memory.config import decision_partial_enabled
from memos.project_memory.decision_prompts import EXTRACT, EXTRACT_PARTIAL


KIND = "decision"
SCOPE = "episode.extract.decision"
LABEL = "decision（成员确定的团队做法）"
LIMIT = "decision"

# Keep the stored category vocabulary compatible with the legacy reader.
_CATEGORY = {"scope": "范围", "external": "对外约定", "internal": "共同约定"}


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
