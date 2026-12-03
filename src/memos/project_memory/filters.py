"""Filters on the project-memory search path.

The request carries one filter for every memory view. Personal memory reads it per cube, so a
filter grouped by source (`{"cube_ua": {...}, "project": {...}}`) reaches project memory as the
`project` group; the global form (`and` / `or`) applies to the whole request. A flat condition
without either form is a per-source map without the project key, so it filters nothing — the
same as personal search. Field, operator and time parsing is shared with get/memory through
`parse_topic_filters`; only the two topic times exist this phase and other fields are rejected.
"""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from memos.project_dbs.item import TimeRange, TopicFilter
from memos.search import resolve_filter_for_cube

from .views import parse_topic_filters


# The filter boundary names, shared with personal memory and get/memory.
_TIME_FIELDS = {"created_at", "updated_at"}
_PROJECT_SOURCE = "project"


def search_filters(request_filter: dict[str, Any] | None) -> list[TopicFilter] | None:
    """The groups that apply to project memory; None when the request filters none."""
    # Personal memory resolves this per cube; `project` is one more source key, so the same
    # routing applies: the `project` group, or the global and/or condition.
    condition = resolve_filter_for_cube(request_filter, _PROJECT_SOURCE)
    if condition is None:
        return None
    if not isinstance(condition, dict):
        raise ValueError("Project memory filter must be an object")
    if not condition:
        return None
    # One level of and/or, as in personal memory; each item is one AND group.
    operator = next((op for op in ("and", "or") if op in condition), None)
    if operator is None:
        return [TopicFilter(**_ranges(condition))]
    items = condition[operator]
    if len(condition) != 1 or not isinstance(items, list) or not items:
        raise ValueError(f"'{operator}' must be a non-empty array without other fields")
    groups = [_ranges(item) for item in items]
    if operator == "or":
        # Storage ORs the groups, so every item stays its own group.
        return [TopicFilter(**group) for group in groups]
    # AND items on one field merge into one TimeRange, e.g. gte + lt.
    merged: dict[str, TimeRange] = {}
    for group in groups:
        for field, time_range in group.items():
            current = merged.setdefault(field, TimeRange())
            for bound in ("eq", "gt", "gte", "lt", "lte"):
                value = getattr(time_range, bound)
                if value is None:
                    continue
                if getattr(current, bound) is not None:
                    # Two bounds for the same operator have no defined meaning.
                    raise ValueError(f"Project memory filter repeats '{bound}' on {field}")
                setattr(current, bound, value)
    return [TopicFilter(**merged)]


def _ranges(condition: Any) -> dict[str, TimeRange]:
    """One AND group, parsed by the same field, operator and time rules as get/memory."""
    if not isinstance(condition, dict) or not condition or set(condition) & {"and", "or"}:
        raise ValueError("A project memory filter condition must be a non-empty, non-nested object")
    # Only the two topic times exist this phase.
    unknown = set(condition) - _TIME_FIELDS
    if unknown:
        raise ValueError(
            "Project memory filters only support created_at and updated_at, got: "
            + ", ".join(map(str, unknown))
        )
    # The shared parser maps the boundary names to create_time / update_time and validates
    # the operators and times.
    _, parsed = parse_topic_filters(condition)
    ranges: dict[str, dict[str, Any]] = defaultdict(dict)
    for field, operator, value in parsed:
        if operator in ranges[field]:
            raise ValueError(f"Project memory filter repeats '{operator}' on {field}")
        ranges[field][operator] = value
    return {field: TimeRange(**ops) for field, ops in ranges.items()}
