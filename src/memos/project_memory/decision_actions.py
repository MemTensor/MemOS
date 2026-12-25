"""Stage-specific handling of malformed Decision operations."""

from __future__ import annotations

from memos.log import get_logger

from .judge import ModelError


logger = get_logger(__name__)


def normalize_writes(result: dict, pending: set) -> dict:
    """A missing type never silently authorizes insertion or unconditional replacement."""
    if not isinstance(result, dict) or not isinstance(result.get("actions"), list):
        return result
    plan = dict(result)
    if plan.get("needs_evidence") is False:
        del plan["needs_evidence"]
    actions = []
    for raw in result["actions"]:
        if not isinstance(raw, dict):
            actions.append(raw)
            continue
        action = {k: v for k, v in raw.items() if v is not None or k == "target_id"}
        for field in ("action", "write_type"):
            if isinstance(action.get(field), str):
                action[field] = action[field].strip().lower()
        if (
            isinstance(action.get("id"), str)
            and action["id"] in pending
            and action.get("write_type") in (None, "")
        ):
            action.pop("write_type", None)
            if action.get("action") in ("active", "archived"):
                action["write_type"] = "modify"
        actions.append(action)
    plan["actions"] = actions
    return plan


def discard(key: str, *, join: bool = False) -> dict:
    kind = "join" if join else "write"
    logger.warning("s4_invalid_action entry_type=decision id=%s action=%s dropped=true", key, kind)
    return {"reject": f"Invalid Decision {kind}"}


def independent_actions(
    result: dict,
    old: list[dict],
    new: list[dict],
    known: dict,
    pending: set,
    pairs: set | None,
    partial: bool,
    matches: dict | None,
) -> dict:
    """Validate independently provable actions, keeping all of a replacement's edges together."""
    from .decision_status import _validated_status
    from .entry_groups import components

    if (
        not isinstance(result, dict)
        or not isinstance(result.get("actions"), list)
        or result.keys() - {"actions", "partial_replacements", "retained_verified"}
    ):
        return {}
    actions = [a for a in result["actions"] if isinstance(a, dict) and isinstance(a.get("id"), str)]
    edges = []
    for item in actions:
        key, target = item["id"], item.get("target_id")
        edge = [key]
        if isinstance(target, str) and (key not in pending or target in pending):
            edge.append(target)
        edges.append(edge)
    accepted = {}
    for group in components(edges):
        keys = group & pending
        if not keys:
            continue
        subset = [a for a in actions if a["id"] in group]
        if result.get("partial_replacements") and any(
            a.get("action") == "archived" for a in subset
        ):
            continue
        try:
            accepted.update(
                _validated_status(
                    {**result, "actions": subset, "partial_replacements": []},
                    old,
                    [row for row in new if row["id"] in keys],
                    known,
                    keys,
                    pairs,
                    {} if partial else None,
                    matches,
                )
            )
        except ModelError:
            if len(subset) == 1 and subset[0].get("action") == "join":
                key = subset[0]["id"]
                accepted[key] = discard(key, join=True)
    return accepted
