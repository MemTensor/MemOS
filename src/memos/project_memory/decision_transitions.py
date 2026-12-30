"""Expand one operation per incoming statement into internal decision transitions."""

from __future__ import annotations

from .decision_select import MAX_TARGETS


def _bind_splits(partials: list, edges: dict, incoming: dict) -> list:
    """Derive split links and local IDs while leaving content and quote checks intact."""
    result = []
    index = 0
    for group in partials:
        if not isinstance(group, dict) or not isinstance(group.get("old_id"), str):
            result.append(group)
            continue
        successors = edges.get(group["old_id"], [])
        group = {"replaced_by": successors, **group}
        if group["replaced_by"] != successors or any(
            incoming[k].get("write_type") != "modify" for k in successors
        ):
            group["replaced_by"] = []
        if isinstance(group.get("retained"), list):
            retained = []
            for item in group["retained"]:
                index += 1
                retained.append({"ref": f"R{index}", **item} if isinstance(item, dict) else item)
            group["retained"] = retained
        result.append(group)
    return result


def expand_operations(output: dict, inputs: dict) -> tuple[dict, dict | None]:
    """Derive predecessor edges and candidate matches. Keep legacy plans readable."""
    actions = output.get("actions") if isinstance(output, dict) else None
    if (
        not isinstance(actions, list)
        or not actions
        or any(
            isinstance(a, dict) and (a.get("action") in ("active", "archived") or "write_type" in a)
            for a in actions
        )
    ):
        return output, None
    if not any(
        isinstance(a, dict)
        and a.get("action") in ("create", "overwrite", "modify", "join", "conflict", "reject")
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
    split_parents = {
        part["old_id"]
        for part in (partials if isinstance(partials, list) else [])
        if isinstance(part, dict) and isinstance(part.get("old_id"), str)
    }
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
            or (op in ("create", "reject")) != (not targets)
        ):
            rows.append({"id": key, "action": "invalid_target"})
            continue
        if (
            op == "modify"
            and target not in split_parents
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
        if op not in ("join", "reject"):
            row.setdefault("reason", "Member statement.")
        rows.append(row)
        incoming[key] = row
    if isinstance(partials, list) and partials:
        partials = _bind_splits(partials, edges, incoming)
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
    return {**output, "partial_replacements": partials, "actions": rows}, matches


def resolve_disputes(
    changes: dict,
    joins: dict,
    pending: set,
    known: dict,
    matches: dict | None,
    direct: bool,
    confirmations: dict,
) -> None:
    """A ruling replaces the disputed parent and every open vote as one unit."""
    from .decision_join import unifying_join
    from .judge import ModelError

    votes = {
        key: row["parent_decision_id"]
        for key, row in known.items()
        if key not in pending and row.get("status") == 2
    }
    for key in pending:
        change = changes.get(key, {})
        selected = {
            m["id"]
            for m in (matches or {}).get(key, ())
            if m.get("relation") == "possible_resolution"
        }
        parents = {
            k
            for k, c in changes.items()
            if c["status"] == 1
            and c.get("target_id") == key
            and known[k].get("status") == 0
            and k not in pending
        }
        retiring = {vote for vote in votes if changes.get(vote, {}).get("target_id") == key}
        if key in joins and selected:
            owner = unifying_join(
                known[key], joins[key], known, confirmations[key].get("confirmed_content")
            )
            if owner and selected == {owner} and owner not in changes:
                continue
            raise ModelError(
                "dec.status a ruling requires overwrite of the disputed parent. For personal support use join alone."
            )
        if change.get("status") == 2 and not selected:
            # A member may amend their own conflict. Authorship and parent are checked below.
            continue
        if any(votes[v] not in parents for v in retiring):
            raise ModelError(
                "dec.status cannot retire an objection alone. Use overwrite on its active parent."
            )
        if direct and change.get("write_type") == "overwrite":
            # The first objection may arrive after this snapshot.
            change["close_objections"] = True
            selected.update(parents.intersection(votes.values()))
        if matches is None:
            selected.update(votes[v] for v in retiring if change.get("write_type") == "overwrite")
        if selected and (
            change.get("write_type") != "overwrite"
            or change.get("status") != 0
            or not selected.issubset(parents)
        ):
            raise ModelError(
                "dec.status a ruling requires overwrite of each disputed active parent. Omit archive actions."
            )
        for vote in retiring:
            if matches is not None and votes[vote] not in selected:
                # Older writers sometimes attached retirement edges to a non-settling edit.
                del changes[vote]
        if not selected:
            continue
        change["resolved_parents"] = sorted(selected)
        for vote, parent in votes.items():
            if parent in selected:
                if vote in changes and vote not in retiring:
                    raise ModelError(
                        "dec.status conflicting dispositions. Use one overwrite for the parent."
                    )
                changes[vote] = {"status": 1, "target_id": key, "reason": change["reason"]}
