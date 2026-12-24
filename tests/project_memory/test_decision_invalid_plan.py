"""Malformed model edges cannot promote a dependent draft or leak model output."""

from unittest.mock import Mock

import pytest

from memos.project_memory.decision_status import judge_batch
from tests.project_memory.test_decision_status import change, event


@pytest.mark.parametrize("bad", [["x"], {"id": "x"}])
def test_bad_retirement_target_keeps_both_sides_out_of_storage(bad):
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            change("a", "archived", bad),
            dict(change("x", "active"), write_type="create"),
            change("y", "active"),
        ]
    }
    result = judge_batch(hub, [event("a", 1)], [event("x", 2), event("y", 3)])
    assert "a" not in result and "reject" in result["x"]
    assert result["y"]["status"] == 0


def test_multiple_retirements_validate_target_type_before_hashing():
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            change("a", "archived", "x"),
            change("b", "archived", "x"),
            dict(change("x", "active", ["bad"]), write_type="overwrite"),
            change("y", "active"),
        ]
    }
    result = judge_batch(hub, [event("a", 1), event("b", 1)], [event("x", 2), event("y", 3)])
    assert "reject" in result["x"] and result["y"]["status"] == 0
    assert not {"a", "b"}.intersection(result)


@pytest.mark.parametrize("write", ["create", "overwrite"])
def test_partial_change_does_not_silently_drop_unchanged_terms(write):
    hub = Mock()
    old = dict(event("d0", 1), content="Limit is 3, interval is 10 seconds.")
    new = dict(event("d1", 2), content="Change only the interval to 20 seconds.")
    hub.write.return_value = {
        "selection": {"d1": "matched", "d1:d0": "partial:d0.c2"},
        "actions": [change("d0", "archived", "d1"), dict(change("d1", "active"), write_type=write)],
        "partial_replacements": [],
    }
    result = judge_batch(
        hub, [old], [new], retained={}, history_matches={"d1": [{"id": "d0", "pending": True}]}
    )
    assert "d0" not in result and "reject" in result["d1"]
    assert hub.write.call_count == 2
