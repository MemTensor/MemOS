"""Weak model plans may contain both supported changes and illegal edges."""

from unittest.mock import Mock

import pytest

from memos.project_memory.decision_status import judge_batch
from tests.project_memory.test_decision_status import change, event


@pytest.mark.parametrize(
    "selection",
    [
        {"d8": "none", "d10": "matched", "d10:d8": "partial:d8.c1"},
        {"d8": "none", "d10:d8": "replace:d8.c1"},
        {"d8": "none", "d10": "matched", "d10:d1": "replace:d1.c1"},
        {"d8": "none", "d10:d4": ["invalid"]},
    ],
)
def test_drop_unauthorized_selection_without_losing_a_same_batch_overwrite(selection):
    old = [event("d4", 1), dict(event("d1", 2, 2), parent_decision_id="d4")]
    incoming = [event("d8", 3), event("d10", 4), event("d11", 4)]
    candidates = {r["id"]: [{"id": "d4", "pending": True}] for r in incoming}
    answer = {
        "selection": {**selection, "d11": "matched", "d11:d4": "join:d4.c1"},
        "actions": [
            change("d8", "archived", "d10"),
            dict(change("d10", "active"), write_type="overwrite"),
            change("d11", "join", "d4"),
        ],
    }
    hub, dependencies = Mock(), {}
    hub.write.return_value = answer
    changes = judge_batch(hub, old, incoming, history_matches=candidates, dependencies=dependencies)
    hub.write.assert_called_once()
    assert changes["d8"]["target_id"] == "d10" and changes["d10"]["status"] == 0
    assert changes["d11"] == {"join": "d4"}
    assert dependencies == {"d8": [], "d10": [], "d11": ["d4"]}


def test_redundant_bad_selection_does_not_undo_valid_parent_match():
    old = [event("d4", 1), dict(event("d1", 2, 2), parent_decision_id="d4")]
    hub = Mock()
    hub.write.return_value = {
        "selection": {"d14": "matched", "d14:d1": "replace:d1.c1", "d14:d4": "join:d4.c1"},
        "actions": [change("d14", "join", "d4")],
    }
    changes = judge_batch(
        hub, old, [event("d14", 3)], history_matches={"d14": [{"id": "d4", "pending": True}]}
    )
    hub.write.assert_called_once()
    assert changes == {"d14": {"join": "d4"}}
