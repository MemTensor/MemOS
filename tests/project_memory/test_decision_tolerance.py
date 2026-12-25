"""Weak model plans may contain both supported changes and illegal edges."""

from unittest.mock import Mock

import pytest

from memos.project_memory.decision_status import judge_batch
from tests.project_memory.test_decision_status import change, event


@pytest.mark.parametrize("first_ref", ["R1", "next"])
def test_retained_references_cannot_shadow_later_drafts_or_other_windows(first_ref):
    from memos.project_memory.entry_checkpoint import checkpoints
    from tests.project_memory import test_decision_retained as partial

    old, new, updates, split = partial._case()
    first = dict(split, retained=[dict(split["retained"][0], ref=first_ref)])
    quote = dict(split["retained"][0]["change_quotes"][0], id="next")
    second = {
        "old_id": "other",
        "replaced_by": ["next"],
        "retained": [dict(split["retained"][0], change_quotes=[quote])],
    }
    hub = Mock()
    fillers = [event(f"f{i}", 3) for i in range(11)]
    hub.write.side_effect = [
        {
            "actions": [*partial._actions(updates), *[change(d["id"], "active") for d in fillers]],
            "partial_replacements": [first],
            "retained_verified": {"D1": True},
        },
        {
            "actions": [change("other", "archived", "next"), change("next", "active")],
            "partial_replacements": [second],
            "retained_verified": {"other": True},
        },
    ]
    saved = {}
    for _ in range(2):
        parts = {}
        with checkpoints(saved, saved.update):
            changes = judge_batch(
                hub,
                [old, dict(old, id="other")],
                [new, *fillers, dict(new, id="next")],
                retained=parts,
            )
        assert len(parts) == 2 and not changes.keys() & parts.keys()
        assert {p["old_id"] for p in parts.values()} == {"D1", "other"}
    assert hub.write.call_count == 2


@pytest.mark.parametrize("checkpoint", [False, True])
def test_previous_judgment_retained_ref_cannot_be_reused(checkpoint):
    from contextlib import nullcontext

    from memos.project_memory.entry_checkpoint import checkpoints
    from tests.project_memory import test_decision_retained as partial

    old, new, updates, split = partial._case()
    hub, parts = Mock(), {"R1": {"old_id": "prior"}}
    hub.write.return_value = {
        "actions": partial._actions(updates),
        "partial_replacements": [split],
        "retained_verified": {"D1": True},
    }
    with checkpoints({}, lambda _: None) if checkpoint else nullcontext():
        judge_batch(hub, [old], [new], retained=parts)
    assert parts["R1"]["old_id"] == "prior"
    assert {value["old_id"] for value in parts.values()} == {"D1", "prior"}
