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


@pytest.mark.parametrize("older", [True, False])
def test_create_with_explicit_retirement_is_one_overwrite(older):
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            dict(change("new", "active"), write_type="create"),
            change("prior", "archived", "new"),
            dict(change("independent", "active"), write_type="create"),
        ]
    }
    incoming = [event("new", 1 if older else 3), event("independent", 4)]
    result = judge_batch(hub, [event("prior", 2)], incoming)
    hub.write.assert_called_once()
    assert result["independent"]["write_type"] == "create"
    assert result["new"]["write_type"] == "overwrite"
    if older:
        assert "prior" not in result
        assert (result["new"]["status"], result["new"]["target_id"]) == (1, "prior")
    else:
        assert result["new"]["status"] == 0
        assert (result["prior"]["status"], result["prior"]["target_id"]) == (1, "new")


@pytest.mark.parametrize(
    ("kind", "expected"), [(" CREATE ", "overwrite"), (None, "modify"), ("   ", "modify")]
)
def test_cosmetic_normalization_preserves_default_write_type(kind, expected):
    hub = Mock()
    action = dict(change("x", " ACTIVE "), write_type=kind, scope_quote=None)
    hub.write.return_value = {
        "needs_evidence": False,
        "actions": [change("a", " ARCHIVED ", "x"), action],
    }
    result = judge_batch(hub, [event("a", 1)], [event("x", 2)], isolate_actions=True)
    assert result["x"]["write_type"] == expected
    assert "scope_omitted" not in result["x"]
    assert action["write_type"] == kind and action["action"] == " ACTIVE "
    hub.write.assert_called_once()


@pytest.mark.parametrize(
    "bad",
    [
        {"updated_content": "pool", "inherit_from": ["a"]},
        {"scope_from": "a", "scope_quote": "pool"},
    ],
)
def test_create_retiring_another_decision_cannot_inherit_text(bad):
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            change("a", "archived", "x"),
            dict(change("x", "active"), write_type="create", **bad),
        ],
    }
    result = judge_batch(hub, [event("a", 1)], [event("x", 2)], isolate_actions=True)
    assert "a" not in result and "reject" in result["x"]
    assert hub.write.call_count == 2
