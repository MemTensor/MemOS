"""Stage-specific handling of malformed Decision operations."""

from __future__ import annotations

from collections import Counter
from typing import TYPE_CHECKING

from memos.log import get_logger

from .decision_evidence import decision_subject
from .decision_join import JoinPlanError
from .decision_plan import bind_references, independent_plans
from .decision_select import SelectionPendingError
from .judge import ModelError
from .types import time_key


if TYPE_CHECKING:
    from collections.abc import Callable


logger = get_logger(__name__)


def _bind_parent(actions: list, key: str, parent: str, siblings: set | None = None) -> bool:
    """Direct IDs and legacy archive edges must name the same predecessor."""
    edges = [
        a.get("id")
        for a in actions
        if isinstance(a, dict)
        and a.get("action") == "archived"
        and a.get("target_id") == key
        and (not siblings or not isinstance(a.get("id"), str) or a["id"] not in siblings)
    ]
    if edges:
        return edges == [parent]
    actions.append(
        {
            "id": parent,
            "action": "archived",
            "target_id": key,
            "reason": "Replaced by a new decision.",
        }
    )
    return True


def _chain_overwrites(actions: list, drafts: list[dict]) -> None:
    """Flatten successive edits in one batch before isolating valid operations."""
    rows = [a for a in actions if isinstance(a, dict) and isinstance(a.get("id"), str)]
    counts = Counter(a["id"] for a in rows)
    by_id = {a["id"]: a for a in rows if counts[a["id"]] == 1}
    heads = {}
    earlier = set()
    for draft in sorted(drafts, key=lambda r: time_key(r.get("chat_time"))):
        key = draft["id"]
        row = by_id.get(key, {})
        if row.get("write_type") == "create":
            earlier.add(key)
        if row.get("write_type") != "overwrite" or row.get("action") not in (None, "active"):
            continue
        subject = decision_subject(draft)
        scope = (subject, frozenset(t["id"] for t in draft.get("topics", ())))
        target = row.get("target_id")
        # Some responses name only the first predecessor and mark every
        # subsequent revision active. Never infer a link across distinct scopes.
        if target in (None, "latest") and subject:
            target = heads.get(scope)
        parent = by_id.get(target) if isinstance(target, str) else None
        if (
            parent
            and target in earlier
            and parent.get("action") in (None, "active")
            and parent.get("write_type") in ("create", "overwrite")
            and not any(a.get("action") == "archived" and a.get("target_id") == key for a in rows)
            and parent.get("target_topic_ids") == row.get("target_topic_ids")
        ):
            for edge in rows:
                if edge.get("action") == "archived" and edge.get("target_id") == target:
                    edge["target_id"] = key
            row.update(action="active", target_id=parent.get("target_id"))
            parent.clear()
            parent.update(
                id=target,
                action="archived",
                target_id=key,
                write_type="overwrite",
                reason="Replaced later in the same batch.",
            )
        earlier.add(key)
        heads[scope] = key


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
    if len(pending) > 1:
        _chain_overwrites(actions, inputs["new_decisions"])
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
            if not _bind_parent(actions, key, parent, pending):
                continue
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
        except (JoinPlanError, SelectionPendingError):
            # Leave this component pending for the existing correction round.
            continue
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
                except (JoinPlanError, SelectionPendingError):
                    continue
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
        if not _bind_parent(actions, key, parent):
            continue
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
