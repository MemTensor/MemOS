"""The model states the operation. The writer derives and validates its effects."""

from unittest.mock import Mock

import pytest

from memos.project_memory.decision_status import judge_batch
from tests.project_memory.test_decision_status import event


def family():
    return [
        dict(event("a", 1), user_ids=["Alice"], content="60 seconds"),
        dict(event("b", 2, 2), user_ids=["Bob"], parent_decision_id="a", content="90 seconds"),
        dict(event("c", 3, 2), user_ids=["Carol"], parent_decision_id="a", content="75 seconds"),
    ]


def act(action, target=None, key="x", **fields):
    return {"id": key, "action": action, **({"target_id": target} if target else {}), **fields}


def judge(old, actions, *, members=("Dan",), inline=True, hub=None, **extra):
    model = hub or Mock()
    model.write.return_value = {"actions": actions, **extra}
    matches = {"x": [{"id": "a", "pending": True}]} if inline else None
    new = [dict(event("x", 4), user_ids=list(members), content="90 seconds")]
    return judge_batch(model, old, new, history_matches=matches, retained={}, isolate_actions=True)


@pytest.mark.parametrize("inline", [True, False])
def test_action_only_targets_are_resolved_by_the_writer(inline):
    old = family()
    assert judge(old, [act("create")], inline=inline)["x"]["write_type"] == "create"
    assert judge(old, [act("join", "b")], inline=inline) == {"x": {"join": "b"}}
    assert judge(old, [act("conflict", "a")], inline=inline)["x"]["status"] == 2
    amend = judge(old, [act("conflict", "b")], members=["Bob"], inline=inline)
    assert amend["x"]["target_id"] == "a" and amend["b"]["target_id"] == "x"
    edit = act("modify", "a", updated_content="90 seconds", inherit_from=[])
    result = judge(old, [edit], inline=inline)
    assert result["a"]["target_id"] == "x" and result["x"]["write_type"] == "modify"


@pytest.mark.parametrize(
    "action",
    [
        act("overwrite", "b"),
        act("conflict", "b"),
        act("modify", "a"),
        act("create", "a"),
        act("overwrite", "unselected"),
        act("join", "unselected"),
        act("modify", "x"),
        act("overwrite", target_ids=["a", "unselected"]),
    ],
)
def test_bad_operation_retries_without_gaining_write_access(action):
    hub = Mock()
    result = judge([*family(), event("unselected", 1)], [action], hub=hub)
    assert hub.write.call_count == 2 and hub.write.call_args.args[2]["validation_error"]
    assert set(result) == {"x"} and result["x"]["failure_code"] == "DECISION_VALIDATION_FAILED"


def test_duplicate_roots_and_same_batch_replacements_need_no_archive_instructions():
    old = [event("a", 1), event("z", 2)]
    result = judge(old, [act("overwrite", target_ids=["a", "z"])], inline=False)
    assert result["a"]["target_id"] == result["z"]["target_id"] == "x"
    hub = Mock()
    hub.write.return_value = {
        "actions": [act("create", key="one"), act("overwrite", "one", key="two")]
    }
    changes = judge_batch(hub, [], [event("one", 1), event("two", 2)], isolate_actions=True)
    assert changes["one"]["status"] == 1 and changes["two"]["status"] == 0


@pytest.mark.parametrize("inline", [True, False])
def test_overwrite_archives_every_open_position_on_that_parent_only(inline):
    other = [event("z", 1), dict(event("z1", 2, 2), parent_decision_id="z")]
    result = judge([*family(), *other], [act("overwrite", "a")], inline=inline)
    assert set(result) == {"a", "b", "c", "x"}
    assert result["x"]["status"] == 0
    assert all(result[k]["status"] == 1 and result[k]["target_id"] == "x" for k in "abc")


@pytest.mark.parametrize("omit", [True, False])
def test_legacy_resolution_completes_missing_retirements(omit):
    from tests.project_memory.test_decision_status import change

    actions = [change("a", "archived", "x"), dict(change("x", "active"), write_type="overwrite")]
    if not omit:
        actions.append(change("b", "archived", "x"))
    result = judge(
        family(),
        actions,
        selection={"x": "matched", "x:a": "resolve:a.c1"},
        partial_replacements=[],
    )
    assert {k for k, v in result.items() if v["status"] == 1} == {"a", "b", "c"}


@pytest.mark.parametrize("bad", ["create", "modify", "vote_only", "join", "conflict"])
def test_contradictory_resolution_is_retried_then_abandoned(bad):
    from tests.project_memory.test_decision_status import change

    actions = {
        "create": [change("a", "archived", "x"), dict(change("x", "active"), write_type="create")],
        "modify": [change("a", "archived", "x"), dict(change("x", "active"), write_type="modify")],
        "vote_only": [
            change("b", "archived", "x"),
            dict(change("x", "active"), write_type="create"),
        ],
        "join": [act("join", "b")],
        "conflict": [act("conflict", "a")],
    }[bad]
    hub = Mock()
    result = judge(
        family(),
        actions,
        hub=hub,
        selection={"x": "matched", "x:a": "resolve:a.c1"},
        partial_replacements=[],
    )
    assert hub.write.call_count == 2
    assert "overwrite" in hub.write.call_args.args[2]["validation_error"]
    assert "full_rewrites" not in hub.write.call_args.args[2]
    assert set(result) == {"x"} and "failure_code" in result["x"]


def test_legacy_vote_retirement_alone_cannot_create_a_second_active():
    from tests.project_memory.test_decision_status import change

    result = judge(
        family(),
        [change("b", "archived", "x"), dict(change("x", "active"), write_type="create")],
        inline=False,
        partial_replacements=[],
    )
    assert set(result) == {"x"} and "failure_code" in result["x"]


def test_correction_can_switch_from_invalid_resolution_to_simple_overwrite():
    hub = Mock()
    hub.write.side_effect = [
        {"actions": [act("create")], "selection": {"x": "matched", "x:a": "resolve:a.c1"}},
        {"actions": [act("overwrite", "a")]},
    ]
    result = judge(family(), [], hub=hub)
    assert hub.write.call_count == 2
    assert all(result[k]["target_id"] == "x" for k in "abc")


@pytest.mark.parametrize(("speaker", "target"), [("Alice", "b"), ("Bob", "a")])
def test_legacy_resolution_join_is_valid_only_for_the_last_opposing_member(speaker, target):
    old = family()[:2]
    old[0]["content"] = old[1]["content"] = "pool"

    # Avoid matching votes by text: use the unique holder on the opposite side.
    def check():
        return judge(
            old,
            [act("join", target)],
            members=[speaker],
            selection={"x": "matched", "x:a": "resolve:a.c1"},
        )

    assert check()["x"]["join"] == target
    old[0 if target == "b" else 1]["user_ids"].append("Other")
    assert "failure_code" in check()["x"]


def test_confirm_then_settle_in_one_batch_keeps_the_original_vote_as_evidence():
    hub = Mock()
    hub.write.return_value = {"actions": [act("join", "b"), act("overwrite", "a", key="ruling")]}
    changes = judge_batch(hub, family(), [event("x", 4), event("ruling", 5)], isolate_actions=True)
    hub.write.assert_called_once()
    assert changes["x"]["join"] == "b" and changes["b"]["target_id"] == "ruling"
    assert changes["ruling"]["status"] == 0


@pytest.mark.parametrize("topics", [1, [{}]])
def test_invalid_ruling_scope_returns_feedback_before_retrying(topics):
    hub = Mock()
    hub.write.side_effect = [
        {"actions": [act("overwrite", "a", target_topic_ids=topics)]},
        {"actions": [act("overwrite", "a")]},
    ]
    changes = judge(family(), [], hub=hub)
    assert "target_topic_ids" in hub.write.call_args.args[2]["validation_error"]
    assert all(changes[k]["target_id"] == "x" for k in "abc")


def test_split_is_derived_from_its_own_modify_action_only():
    from tests.project_memory.test_decision_routing import NEW, OLD, REST, _event, _partial

    hub = Mock()
    data = _partial("a", "x")
    part = data["partial_replacements"][0]
    del part["replaced_by"], part["retained"][0]["ref"]
    data["actions"] = [act("modify", "a"), act("modify", "b", key="y")]
    hub.write.return_value = data
    parts = {}
    result = judge_batch(
        hub,
        [_event("a", 1, OLD), event("b", 1)],
        [_event("x", 2, NEW), event("y", 3)],
        retained=parts,
        isolate_actions=True,
    )
    assert result["a"]["target_id"] == "x"
    assert parts["R1"]["content"] == REST and parts["R1"]["replaced_by"] == ["x"]
    assert "b" not in result and "failure_code" in result["y"]
