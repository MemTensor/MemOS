"""Partition a failed model plan without separating dependent writes."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from .entry_groups import components


if TYPE_CHECKING:
    from collections.abc import Iterator


def normalize_plan(output: Any) -> Any:
    """Accept cosmetic differences only. Missing actions never imply active."""
    if not isinstance(output, dict):
        return output
    plan = dict(output)
    if not isinstance(plan.get("actions"), list):
        return plan
    if not plan.get("needs_evidence"):
        plan.pop("needs_evidence", None)
    actions = []
    for raw in plan["actions"]:
        if not isinstance(raw, dict):
            actions.append(raw)
            continue
        item = {k: v for k, v in raw.items() if v is not None or k == "target_id"}
        for field in ("action", "write_type"):
            if isinstance(item.get(field), str):
                item[field] = item[field].strip().lower()
        actions.append(item)
    plan["actions"] = actions
    return plan


def independent_plans(
    plan: Any, pending: set[str], old: list[dict]
) -> Iterator[tuple[dict, set[str]]]:
    """Include both ends of each write and every retained fragment in one component."""
    if not isinstance(plan, dict) or not isinstance(plan.get("actions"), list):
        return
    if plan.keys() - {"actions", "partial_replacements", "retained_verified"}:
        return
    splits = plan.get("partial_replacements", [])
    if not isinstance(splits, list):
        return
    edges = [[key] for key in pending]
    edges.extend(
        [row["id"], version["id"]] for row in old for version in row.get("historical_versions", [])
    )
    actions = []
    for item in plan["actions"]:
        if not isinstance(item, dict):
            continue
        # A malformed list/object can still name its intended successor.
        # Keep those dependencies together for rejection, never for approval.
        fields = (item.get("id"), item.get("target_id"))
        edge = [v for v in fields if isinstance(v, str) and v]
        refs = [v for v in fields if isinstance(v, list | dict)]
        while refs:
            ref = refs.pop()
            if isinstance(ref, str) and ref in pending:
                edge.append(ref)
            elif isinstance(ref, list):
                refs.extend(ref)
            elif isinstance(ref, dict):
                refs.extend(ref.values())
        if edge:
            actions.append((edge[0], item))
            edges.append(edge)
    for split in splits:
        # An unidentified split might describe any retirement. Do not turn an
        # unverified partial change into a full one by dropping that split.
        if not isinstance(split, dict) or not isinstance(split.get("old_id"), str):
            return
        edge = [split["old_id"]]
        if isinstance(split.get("replaced_by"), list):
            edge.extend(k for k in split["replaced_by"] if isinstance(k, str))
        if isinstance(split.get("retained"), list):
            edge.extend(
                r["ref"]
                for r in split["retained"]
                if isinstance(r, dict) and isinstance(r.get("ref"), str)
            )
        edges.append(edge)
    for group in components(edges):
        keys = pending & group
        if not keys:
            continue
        part = {"actions": [item for key, item in actions if key in group]}
        if "partial_replacements" in plan:
            part["partial_replacements"] = [s for s in splits if s["old_id"] in group]
        verified = plan.get("retained_verified")
        if isinstance(verified, dict):
            part["retained_verified"] = {k: v for k, v in verified.items() if k in group}
        yield part, keys


def bind_references(parts: dict, updates: dict, reserved: set[str]) -> tuple[dict, dict]:
    """A model's retained refs are local to one reply, including on checkpoint replay."""
    collisions = reserved & parts.keys()
    if not collisions:
        return parts, updates
    aliases = {}
    index = 0
    for ref in sorted(collisions):
        while (label := f"_retained_{index}") in reserved or label in parts:
            index += 1
        aliases[ref] = label
        index += 1
    return (
        {aliases.get(k, k): v for k, v in parts.items()},
        {
            k: dict(v, target_id=aliases[v["target_id"]]) if v.get("target_id") in aliases else v
            for k, v in updates.items()
        },
    )
