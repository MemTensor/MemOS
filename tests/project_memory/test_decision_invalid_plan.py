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
