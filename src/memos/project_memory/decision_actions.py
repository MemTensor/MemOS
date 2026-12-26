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


def normalize_writes(result: dict, pending: set, inputs: dict) -> dict:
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
    # A direct overwrite needs only its predecessor. Resolve "latest" inside
    # this draft's eligible set, never by the global order of the Space.
    for row in list(actions):
        if (
            not isinstance(row, dict)
            or row.get("write_type") != "overwrite"
            or row.get("action") not in (None, "active")
        ):
            continue
        key = row.get("id")
        if not isinstance(key, str) or key not in pending:
            continue
        parent = row.get("target_id")
        if parent == "latest":
            roots = inputs.get("history_candidates", {}).get(key)
            if roots is None:
                roots = (
                    [m["id"] for m in inputs.get("history_matches", {}).get(key, [])]
                    if "history_matches" in inputs
                    else [
                        item["id"]
                        for item in inputs["existing_decisions"]
                        if item.get("status") == 0
                    ]
                )
            if len(roots) != 1:
                continue
            parent = roots[0]
            row["target_mode"] = "latest"
        if isinstance(parent, str) and parent != key and parent not in pending:
            edges = [
                a
                for a in actions
                if isinstance(a, dict)
                and a.get("action") == "archived"
                and a.get("target_id") == key
            ]
            if edges and [a.get("id") for a in edges] != [parent]:
                continue
            if not edges:
                actions.append(
                    {
                        "id": parent,
                        "action": "archived",
                        "target_id": key,
                        "reason": "Replaced by a new decision.",
                    }
                )
            row.update(action="active", target_id=None)
            plan.setdefault("partial_replacements", [])
        row.setdefault("reason", "Replaced the previous decision.")
    plan["actions"] = actions
    return plan


def discard(key: str, *, join: bool = False, code: str = "DECISION_VALIDATION_FAILED") -> dict:
    """Reject only the invalid action. The planner can still insert the draft."""
    kind = "join" if join else "write"
    logger.warning(
        "s4_invalid_action entry_type=decision id=%s action=%s reason=%s invalid_operation=true",
        key,
        kind,
        code,
    )
    return {"reject": f"Invalid Decision {kind}", "failure_code": code}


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


def rewrite_targets(plan: dict, remaining: set[str], known: dict) -> dict[str, str]:
    """Bind a correction to an unambiguous existing predecessor of a failed edit."""
    actions = plan.get("actions") if isinstance(plan, dict) else None
    if not isinstance(actions, list):
        return {}
    rows = [r for r in actions if isinstance(r, dict) and isinstance(r.get("id"), str)]
    counts = Counter(r["id"] for r in rows)
    targets = {}
    for row in rows:
        key = row["id"]
        if (
            key not in remaining
            or counts[key] != 1
            or row.get("action") != "active"
            or row.get("write_type") not in ("modify", "overwrite")
        ):
            continue
        # On a queued retry the server already resolved the current revision,
        # even if the rejected plan quoted an unknown ID.
        pinned = known[key].get("required_target")
        if pinned and pinned in known and pinned not in remaining:
            targets[key] = pinned
            continue
        parents = [
            r["id"] for r in rows if r.get("action") == "archived" and r.get("target_id") == key
        ]
        if len(parents) != 1:
            continue
        parent = parents[0]
        if (
            counts[parent] == 1
            and parent not in remaining
            and known.get(parent, {}).get("status") == 0
        ):
            targets[key] = parent
    return targets


def bind_rewrites(plan: dict, feedback: dict) -> dict:
    """Expand a full-body correction into the same edges used by an ordinary overwrite."""
    targets = feedback["full_rewrites"]
    actions = plan.get("actions") if isinstance(plan, dict) else None
    if not isinstance(actions, list):
        return plan
    previous = {
        row["id"]: row
        for row in feedback.get("previous_actions", [])
        if isinstance(row, dict) and isinstance(row.get("id"), str)
    }
    actions = list(actions)
    for key, parent in targets.items():
        rows = [r for r in actions if isinstance(r, dict) and r.get("id") == key]
        if len(rows) != 1 or rows[0].get("action") not in (None, "active"):
            continue
        row = rows[0]
        if row.get("target_id") not in (None, parent, "latest"):
            continue
        # Older models sometimes repeat the archived edge and stale source labels.
        # The bound target supplies the edge. No inherited quote is needed for a new body.
        edges = [
            r
            for r in actions
            if isinstance(r, dict) and r.get("action") == "archived" and r.get("target_id") == key
        ]
        if edges and [r.get("id") for r in edges] != [parent]:
            continue
        if not edges:
            actions.append(
                {
                    "id": parent,
                    "action": "archived",
                    "target_id": key,
                    "reason": "Replaced by a complete revision.",
                }
            )
        original = {**previous.get(key, {}), **row}
        action = {
            k: original[k]
            for k in ("target_mode", "target_topic_ids", "topic_change_quote")
            if k in original and original[k] is not None
        }
        action.update(
            id=key,
            action="active",
            target_id=None,
            write_type="overwrite",
            reason="Full replacement after an invalid edit.",
            updated_content=row.get("updated_content"),
            inherit_from=[],
        )
        actions[actions.index(row)] = action
    return {
        **plan,
        "actions": actions,
        "partial_replacements": plan.get("partial_replacements", []),
    }
