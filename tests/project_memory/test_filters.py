"""Search-path project filters: global and/or form, the `project` group, field names.

The search API carries one filter for personal and project memory. Personal memory reads it
per cube, so project memory reads the `project` group when the filter is grouped by source,
and the whole condition for the global (and/or) form. Only topic times exist this phase.
"""

from __future__ import annotations

from datetime import datetime

import pytest

from memos.project_memory.filters import search_filters


def at(day: str, hour: int = 0) -> datetime:
    return datetime.fromisoformat(f"{day}T{hour:02d}:00:00+00:00")


def test_no_filter_means_no_conditions():
    assert search_filters(None) is None
    assert search_filters({}) is None


def test_global_and_conditions_apply_to_the_whole_condition():
    filters = search_filters(
        {
            "and": [
                {"created_at": {"gte": "2026-11-01T00:00:00+08:00"}},
                {"updated_at": {"lt": "2026-11-20T00:00:00+08:00"}},
            ]
        }
    )
    assert len(filters) == 1
    assert filters[0].create_time.gte == at("2026-10-31", 16)
    assert filters[0].update_time.lt == at("2026-11-19", 16)


def test_global_or_conditions_become_one_group_each():
    filters = search_filters(
        {
            "or": [
                {"created_at": {"gte": "2026-11-01T00:00:00+00:00"}},
                {"updated_at": {"lte": "2026-11-20T00:00:00+00:00"}},
            ]
        }
    )
    assert [group.model_dump(exclude_none=True) for group in filters] == [
        {"create_time": {"gte": at("2026-11-01")}},
        {"update_time": {"lte": at("2026-11-20")}},
    ]


def test_project_group_is_used_when_the_filter_is_grouped_by_source():
    filters = search_filters(
        {
            "cube_ua": {"and": [{"agent_id": "agent_a"}]},
            "project": {"and": [{"updated_at": {"gte": "2026-11-01T00:00:00+00:00"}}]},
        }
    )
    assert len(filters) == 1
    assert filters[0].update_time.gte == at("2026-11-01")


def test_cube_groups_without_project_do_not_filter_project_memory():
    assert search_filters({"cube_ua": {"and": [{"agent_id": "agent_a"}]}}) is None


def test_a_flat_time_condition_is_not_a_global_condition():
    # Same as personal search: a flat dict is a per-source map without the project key.
    assert search_filters({"created_at": {"gte": "2026-11-01T00:00:00+00:00"}}) is None


def test_a_bare_date_value_is_rejected():
    # Only operator objects are supported; a bare value has no defined time semantics.
    with pytest.raises(ValueError):
        search_filters({"and": [{"created_at": "2026-11-01"}]})


def test_fields_in_one_condition_are_anded():
    filters = search_filters(
        {"and": [{"created_at": {"gte": "2026-11-01"}, "updated_at": {"lte": "2026-11-20"}}]}
    )
    assert filters[0].create_time.gte == at("2026-11-01")
    assert filters[0].update_time.lte == at("2026-11-20")


@pytest.mark.parametrize(
    "condition",
    [
        {"create_time": {"gte": "2026-11-01T00:00:00+00:00"}},
        {"updated_at": {"gte": "2026-11-01T00:00:00+00:00"}, "agent_id": "agent_a"},
    ],
)
def test_fields_other_than_the_two_times_are_rejected(condition):
    with pytest.raises(ValueError):
        search_filters({"and": [condition]})


def test_nested_and_or_is_rejected():
    with pytest.raises(ValueError):
        search_filters(
            {
                "and": [
                    {"created_at": {"gte": "2026-11-01"}},
                    {"or": [{"updated_at": {"lt": "2026-11-20"}}]},
                ]
            }
        )


def test_empty_or_badly_shaped_conditions_are_rejected():
    for condition in ({"and": []}, {"and": "x"}, {"or": [1]}, {"and": [{}]}):
        with pytest.raises(ValueError):
            search_filters(condition)


@pytest.mark.parametrize("operator", ["gt", "gte", "lt", "lte", "eq"])
def test_each_supported_operator_is_kept(operator):
    filters = search_filters({"and": [{"created_at": {operator: "2026-11-01"}}]})
    assert getattr(filters[0].create_time, operator) == at("2026-11-01")


def test_operator_objects_follow_the_get_memory_rules():
    filters = search_filters({"and": [{"created_at": {"eq": "2026-11-01"}}]})
    assert filters[0].create_time.eq == at("2026-11-01")
    with pytest.raises(ValueError):
        search_filters({"and": [{"created_at": {"in": ["2026-11-01"]}}]})


def test_and_merges_distinct_bounds_on_the_same_field():
    filters = search_filters(
        {"and": [{"created_at": {"gte": "2026-11-01"}}, {"created_at": {"lt": "2026-11-20"}}]}
    )
    assert filters[0].create_time.gte == at("2026-11-01")
    assert filters[0].create_time.lt == at("2026-11-20")


def test_duplicate_bound_of_the_same_operator_is_rejected():
    with pytest.raises(ValueError):
        search_filters(
            {"and": [{"created_at": {"gte": "2026-11-01"}}, {"created_at": {"gte": "2026-11-02"}}]}
        )


def test_project_group_cannot_be_mixed_with_global_logic():
    with pytest.raises(ValueError):
        search_filters({"and": [{"created_at": {"gte": "2026-11-01"}}], "project": {}})
