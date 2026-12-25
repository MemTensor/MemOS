"""Stage-specific handling of malformed Decision operations."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from memos.log import get_logger

from .decision_plan import bind_references, independent_plans
from .judge import ModelError


if TYPE_CHECKING:
    from collections.abc import Callable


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
    result: dict, old: list[dict], pending: set[str], validate: Callable
) -> tuple[dict, dict]:
    """Keep a replacement and its evidence together. A failed join cannot veto its target."""
    accepted, retained = {}, {}
    for plan, keys in independent_plans(result, pending, old):
        try:
            changes, parts = validate(plan, keys)
        except ModelError:
            # A join never has a successor. Isolate it only if its ID is
            # unambiguous. Duplicate actions still need a corrected plan.
            actions = plan["actions"]
            counts = Counter(item["id"] for item in actions if isinstance(item.get("id"), str))
            joins = {
                item["id"]: item
                for item in actions
                if item.get("action") == "join"
                and isinstance(item.get("id"), str)
                and item["id"] in keys
                and counts[item["id"]] == 1
            }
            if not joins:
                continue
            base = [
                item
                for item in actions
                if not isinstance(item.get("id"), str) or item["id"] not in joins
            ]
            remaining = keys - joins.keys()
            try:
                changes, parts = validate({**plan, "actions": base}, remaining)
            except ModelError:
                accepted.update({key: discard(key, join=True) for key in joins})
                continue
            for key, join in joins.items():
                try:
                    checked, _ = validate({**plan, "actions": [*base, join]}, remaining | {key})
                    changes[key] = checked[key]
                except ModelError:
                    changes[key] = discard(key, join=True)
        parts, changes = bind_references(parts, changes, pending | retained.keys())
        accepted.update(changes)
        retained.update(parts)
    return accepted, retained
