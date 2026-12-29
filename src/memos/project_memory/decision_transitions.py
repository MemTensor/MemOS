"""Expand one operation per incoming statement into internal decision transitions."""

from __future__ import annotations

from .decision_select import MAX_TARGETS


def expand_operations(output: dict, inputs: dict) -> tuple[dict, dict | None]:
    """Derive predecessor edges and candidate matches. Keep legacy plans readable."""
    actions = output.get("actions") if isinstance(output, dict) else None
    if (
        not isinstance(actions, list)
        or not actions
        or any(
            isinstance(a, dict)
            and (a.get("action") in ("active", "archived", "reject") or "write_type" in a)
            for a in actions
        )
    ):
        return output, None
    if not any(
        isinstance(a, dict)
        and a.get("action") in ("create", "overwrite", "modify", "join", "conflict")
        for a in actions
    ):
        return output, None
    old = {r["id"]: r for r in inputs["existing_decisions"]}
    owners = {v["id"]: r["id"] for r in old.values() for v in r.get("history", [])}
    owners.update({k: r.get("parent_decision_id") for k, r in old.items() if r.get("status") == 2})
    pending = {r["id"] for r in inputs["new_decisions"]}
    candidates = inputs.get("history_candidates", {})
    matches = {}
    partials = output.get("partial_replacements", [])
    rows = []
    incoming = {}
    edges = {}
    for raw in actions:
        if (
            not isinstance(raw, dict)
            or not isinstance(raw.get("id"), str)
            or raw["id"] not in pending
        ):
            rows.append(raw)
            continue
        key = raw["id"]
        op = raw.get("action")
        target = raw.get("target_id")
        targets = raw.get("target_ids", [target] if target is not None else [])
        if (
            not isinstance(targets, list)
            or not all(isinstance(t, str) and t and t != key for t in targets)
            or len(set(targets)) != len(targets)
            or len(targets) > MAX_TARGETS
            or ("target_ids" in raw and (op != "overwrite" or target is not None))
            or (op == "create") != (not targets)
        ):
            rows.append({"id": key, "action": "invalid_target"})
            continue
        if (
            op == "modify"
            and not partials
            and not {"updated_content", "inherit_from"} <= raw.keys()
        ):
            rows.append({"id": key, "action": "incomplete_modify"})
            continue
        roots = [owners.get(t, t) for t in targets if t not in pending]
        matches[key] = [{"id": r, "direct": True} for r in roots if r in candidates.get(key, ())]
        row = dict(raw)
        row.pop("target_ids", None)
        if op in ("create", "modify", "overwrite"):
            row.update(action="active", write_type=op, target_id=None)
            for source in targets:
                edges.setdefault(source, []).append(key)
        elif op == "conflict" and old.get(target, {}).get("status") == 2:
            # A named objection is a personal amendment, never a new parent.
            row["target_id"] = owners[target]
            edges.setdefault(target, []).append(key)
        if op != "join":
            row.setdefault("reason", "Member statement.")
        rows.append(row)
        incoming[key] = row
    for source, successors in edges.items():
        if len(successors) > 1 and not (
            isinstance(partials, list)
            and any(
                isinstance(part, dict)
                and part.get("old_id") == source
                and part.get("replaced_by") == successors
                for part in partials
            )
        ):
            for key in successors:
                incoming[key]["action"] = "ambiguous_replacement"
            continue
        successor = successors[0]
        if source in incoming:
            earlier = incoming[source]
            if earlier.get("write_type") != "create":
                earlier["action"] = "invalid_predecessor"
                continue
            earlier.update(
                action="archived", write_type=incoming[successor]["write_type"], target_id=successor
            )
        else:
            rows.append(
                {
                    "id": source,
                    "action": "archived",
                    "target_id": successor,
                    "reason": "Replaced by a later statement.",
                }
            )
    return {"partial_replacements": [], **output, "actions": rows}, matches
