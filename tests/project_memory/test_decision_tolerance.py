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


@pytest.mark.parametrize(
    "invalid",
    [
        [change("x", "active"), change("x", "reject")],
        [change("x", "join", [])],
        [change("x", "archived", ["b"])],
        [dict(change("x", "active"), reason="nul\x00byte")],
        [dict(change("x", "active"), reason="bad\ud800")],
        [change("x", [])],
        [],
    ],
)
def test_invalid_successor_drops_its_entire_component_but_keeps_a_valid_overwrite(invalid):
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            change("a", "archived", "x"),
            *invalid,
            change("y", "join", "x"),
            change("b", "archived", "z"),
            dict(change("z", " ACTIVE "), write_type=" CREATE ", scope_quote=None),
        ]
    }
    changes = judge_batch(hub, [event("a", 1), event("b", 1)], [event(k, 3) for k in "xyz"])
    hub.write.assert_called_once()
    assert "a" not in changes and "reject" in changes["x"] and "reject" in changes["y"]
    assert changes["b"]["target_id"] == "z" and changes["z"]["write_type"] == "overwrite"


def test_unverified_split_keeps_old_rule_and_independent_create():
    from tests.project_memory import test_decision_retained as partial

    old, new, updates, split = partial._case()
    hub, parts = Mock(), {}
    hub.write.return_value = {
        "actions": [*partial._actions(updates), change("x", "active")],
        "partial_replacements": [split],
        "retained_verified": {"D1": False},
    }
    changes = judge_batch(hub, [old], [new, event("x", 3)], retained=parts)
    assert not parts and "D1" not in changes and "reject" in changes["D2"]
    assert changes["x"]["status"] == 0


@pytest.mark.parametrize("payload", [None, {}, {"needs_evidence": True}, {"actions": [None]}])
def test_bounded_correction_then_reject(payload):
    hub = Mock()
    hub.write.return_value = payload
    changes = judge_batch(hub, [], [event("x", 3)])
    assert "reject" in changes["x"] and hub.write.call_count == 2


def test_bad_selection_prevents_an_unsupported_create_but_keeps_an_independent_join():
    hub = Mock()
    old = [event("d4", 1), dict(event("d1", 2, 2), parent_decision_id="d4")]
    incoming = [event("x", 3), event("y", 3)]
    hub.write.return_value = {
        "selection": {"x": "matched", "x:d1": "join:d1.c1", "y": "matched", "y:d4": "join:d4.c1"},
        "actions": [change("x", "active"), change("y", "join", "d4")],
    }
    candidates = {r["id"]: [{"id": "d4", "pending": True}] for r in incoming}
    changes = judge_batch(hub, old, incoming, history_matches=candidates)
    assert "reject" in changes["x"] and changes["y"] == {"join": "d4"}
    hub.write.assert_called_once()


def test_decoding_failure_is_skippable_but_provider_and_programming_failures_are_not():
    from memos.project_memory.judge import ModelOutputError, ModelRequestError

    hub = Mock()
    hub.write.side_effect = ModelOutputError("invalid JSON")
    assert "reject" in judge_batch(hub, [], [event("x", 3)])["x"]
    for failure in (ModelRequestError, TypeError):
        hub.write.side_effect = failure("provider or code fault")
        with pytest.raises(failure):
            judge_batch(hub, [], [event("x", 3)])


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


@pytest.mark.parametrize("retired", ["d4", "other"])
def test_only_an_explicit_retirement_of_own_candidate_can_recover_bad_selection(retired):
    old = [event("d4", 1), dict(event("d1", 2, 2), parent_decision_id="d4"), event("other", 1)]
    hub, deps = Mock(), {}
    hub.write.return_value = {
        "selection": {"x": "matched", "x:d1": "replace:d1.c1", "y": "none"},
        "actions": [
            change(retired, "archived", "x"),
            dict(change("x", "active"), write_type="create"),
            change("y", "active"),
        ],
        "partial_replacements": [],
    }
    updates = judge_batch(
        hub,
        old,
        [event("x", 3), event("y", 3)],
        history_matches={
            "x": [{"id": "d4", "pending": True}],
            "y": [{"id": "other", "pending": True}],
        },
        retained={},
        dependencies=deps,
    )
    hub.write.assert_called_once()
    assert updates["y"]["status"] == 0
    if retired == "d4":
        assert updates["x"]["write_type"] == "overwrite"
        assert updates["d4"]["target_id"] == "x" and deps["x"] == ["d4"]
        assert "d1" not in updates
    else:
        assert "reject" in updates["x"] and "other" not in updates and not deps["x"]


def test_unauthorized_pair_cannot_become_none_and_create_a_second_rule():
    hub = Mock()
    hub.write.return_value = {
        "selection": {"x": "none", "x:ghost": "replace:ghost.c1"},
        "actions": [change("x", "active")],
    }
    updates = judge_batch(
        hub,
        [event("d4", 1)],
        [event("x", 2)],
        history_matches={"x": [{"id": "d4", "pending": True}]},
    )
    assert "reject" in updates["x"]


def test_historical_amendment_cannot_outlive_a_failed_parent_change():
    from memos.project_memory.decision_plan import independent_plans

    plan = {
        "actions": [
            change("x", "historical", "d4.h1"),
            change("d4", "archived", "y"),
            change("y", "active"),
            change("z", "reject"),
        ]
    }
    old = [dict(event("d4", 3), historical_versions=[{"id": "d4.h1"}])]
    groups = [keys for _, keys in independent_plans(plan, {"x", "y", "z"}, old)]
    assert len(groups) == 2 and {"x", "y"} in groups
