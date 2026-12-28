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
    changes = judge_batch(
        hub,
        old,
        incoming,
        history_matches=candidates,
        dependencies=dependencies,
        isolate_actions=True,
    )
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
        hub,
        old,
        [event("d14", 3)],
        isolate_actions=True,
        history_matches={"d14": [{"id": "d4", "pending": True}]},
    )
    hub.write.assert_called_once()
    assert changes == {"d14": {"join": "d4"}}


def test_bad_selection_prevents_an_unsupported_create_but_keeps_an_independent_join():
    hub = Mock()
    old = [event("d4", 1), dict(event("d1", 2, 2), parent_decision_id="d4")]
    incoming = [event("x", 3), event("y", 3)]
    hub.write.return_value = {
        "selection": {"x": "matched", "x:d1": "join:d1.c1", "y": "matched", "y:d4": "join:d4.c1"},
        "actions": [dict(change("x", "active"), write_type="create"), change("y", "join", "d4")],
    }
    candidates = {r["id"]: [{"id": "d4", "pending": True}] for r in incoming}
    changes = judge_batch(hub, old, incoming, history_matches=candidates, isolate_actions=True)
    assert "reject" in changes["x"] and changes["y"] == {"join": "d4"}
    assert hub.write.call_count == 2
    assert hub.write.call_args.args[2]["new_decisions"] == [incoming[0]]


@pytest.mark.parametrize("retired", ["d4", "other"])
def test_only_an_explicit_retirement_of_own_candidate_can_recover_bad_selection(retired):
    old = [event("d4", 1), event("d1", 2), event("other", 1)]
    hub, deps = Mock(), {}
    hub.write.return_value = {
        "selection": {"x": "matched", "x:d1": "replace:d1.c1", "y": "none"},
        "actions": [
            change(retired, "archived", "x"),
            dict(change("x", "active"), write_type="create"),
            dict(change("y", "active"), write_type="create"),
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
        isolate_actions=True,
    )
    assert hub.write.call_count == (1 if retired == "d4" else 2)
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
        "actions": [dict(change("x", "active"), write_type="create")],
    }
    updates = judge_batch(
        hub,
        [event("d4", 1)],
        [event("x", 2)],
        isolate_actions=True,
        history_matches={"x": [{"id": "d4", "pending": True}]},
    )
    assert "reject" in updates["x"]


def test_selection_diagnostic_identifies_the_pair_kind_and_position_without_payload(caplog):
    from memos.project_memory.decision_select import status_matches

    inputs = {
        "history_candidates": {"d2": ["d0"]},
        "history_clauses": {"d0": {"d0.c1": "private clause"}},
        "existing_decisions": [{"id": "d0", "status": 0}, {"id": "d1", "status": 2}],
        "new_decisions": [{"id": "d2"}, {"id": "d3"}],
    }
    status_matches(
        inputs,
        {
            "d2": "none",
            "d2:d1": "private choice",
            "d2:d3": "private choice",
            "d2:private-key": "private choice",
        },
        [],
    )
    assert "category=objection_target" in caplog.text and "index=1" in caplog.text
    assert "category=same_batch_target" in caplog.text and "index=2" in caplog.text
    assert "category=unknown_target" in caplog.text and "index=3" in caplog.text
    assert "private" not in caplog.text


@pytest.mark.parametrize("choice", ["incomplete", "overflow"])
def test_incomplete_selection_cannot_be_authorized_by_retirement(choice):
    hub = Mock()
    hub.write.return_value = {
        "selection": {"x": choice},
        "actions": [
            change("d4", "archived", "x"),
            dict(change("x", "active"), write_type="overwrite"),
        ],
    }
    updates = judge_batch(
        hub,
        [event("d4", 1)],
        [event("x", 2)],
        isolate_actions=True,
        history_matches={"x": [{"id": "d4", "pending": True}]},
    )
    assert "reject" in updates["x"] and "d4" not in updates
    assert hub.write.call_count == 2


@pytest.mark.parametrize("choice", ["incomplete", {"choice": "overflow"}])
def test_declared_missing_evidence_blocks_recovery_even_with_a_malformed_choice(choice):
    hub = Mock()
    hub.write.return_value = {
        "selection": {"x": choice, "x:d4": []},
        "actions": [
            change("d4", "archived", "x"),
            dict(change("x", "active"), write_type="overwrite"),
        ],
    }
    updates = judge_batch(
        hub,
        [event("d4", 1)],
        [event("x", 2)],
        isolate_actions=True,
        history_matches={"x": [{"id": "d4", "pending": True}]},
    )
    assert "reject" in updates["x"] and "d4" not in updates


def test_invalid_confirmation_cannot_authorize_an_unsupported_create():
    hub = Mock()
    hub.write.return_value = {
        "selection": {"x": "matched", "x:ghost": "replace:ghost.c1", "y": "none"},
        "actions": [
            dict(change("y", "join", "x"), confirmed_content="bad"),
            dict(change("x", "active"), write_type="create"),
        ],
    }
    updates = judge_batch(
        hub,
        [event("d4", 1)],
        [event("x", 2), event("y", 3)],
        isolate_actions=True,
        history_matches={k: [{"id": "d4", "pending": True}] for k in ("x", "y")},
    )
    assert "reject" in updates["x"] and "reject" in updates["y"]


@pytest.mark.parametrize("write", ["overwrite", "create"])
@pytest.mark.parametrize(
    "selection",
    [
        {"x": "matched", "x:d4": "partial:d4.c1", "x:d3": []},
        {"x": "matched", "x:d4": {"choice": "partial:d4.c1"}, "x:d3": []},
        {"x": "matched", "x:d4": "partial:d4.c999"},
        {"x": {"choice": "matched"}, "x:d4": {"choice": "partial:d4.c999"}},
        {"x": "none", "x:ghost": "bad"},
        {"x": {"choice": "none"}, "x:d4": "replace:d4.c1"},
        {"x": "matched", "x:d4": "none"},
        {"x": "matched", "x:d4": {"choice": "none"}},
        {"answers": {"x": "incomplete"}, "junk": "extra"},
        {"answers": {"x": {"choice": "none"}}, "x": "matched"},
        {"answers": {"x": "matched", "x:d4": "partial:d4.c1"}, "extra": True},
    ],
)
def test_only_resolved_candidates_can_receive_a_full_overwrite(selection, write):
    hub = Mock()
    old = [dict(event("d4", 1), content="Pool is 8. Timeout is 10 seconds."), event("d3", 1)]
    incoming = [dict(event("x", 2), content="Pool is 4."), event("y", 3)]
    hub.write.return_value = {
        "selection": selection,
        "actions": [
            change("d4", "archived", "x"),
            dict(change("x", "active"), write_type=write),
            dict(change("y", "active"), write_type="create"),
        ],
        "partial_replacements": [],
    }
    updates = judge_batch(
        hub,
        old,
        incoming,
        history_matches={"x": [{"id": k, "pending": True} for k in ("d4", "d3")]},
        isolate_actions=True,
        retained={},
    )
    if selection.get("x") == "matched" and selection.get("x:d4") in (
        "partial:d4.c1",
        {"choice": "partial:d4.c1"},
    ):
        assert updates["d4"]["target_id"] == "x" and updates["x"]["write_type"] == "overwrite"
        assert updates["y"]["write_type"] == "create"
        hub.write.assert_called_once()
        return
    assert "d4" not in updates and "reject" in updates["x"]
    assert updates["y"]["write_type"] == "create"
    assert hub.write.call_count == 2
    assert hub.write.call_args.args[2]["new_decisions"] == incoming[:1]


@pytest.mark.parametrize("choice", ["partial:d4.c1", {"choice": "partial:d4.c1"}])
def test_valid_partial_choice_survives_a_corrupt_sibling_pair_without_losing_its_constraints(
    choice,
):
    from memos.project_memory.decision_select import status_matches

    inputs = {
        "history_candidates": {"x": ["d4", "d3"]},
        "history_clauses": {"d4": {"d4.c1": "Pool is 8."}, "d3": {"d3.c1": "Other."}},
        "existing_decisions": [event("d4", 1), event("d3", 1)],
        "new_decisions": [event("x", 2)],
    }
    matches, invalid = status_matches(
        inputs,
        {"answers": {"x": "matched", "x:d4": choice, "x:d3": []}},
        [change("d4", "archived", "x"), dict(change("x", "active"), write_type="overwrite")],
    )
    assert not invalid
    assert matches["x"] == [
        {
            "id": "d4",
            "clause": "d4.c1",
            "clause_text": "Pool is 8.",
            "relation": "possible_partial_replace",
        }
    ]
