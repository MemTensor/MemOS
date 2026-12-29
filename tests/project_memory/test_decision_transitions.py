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
