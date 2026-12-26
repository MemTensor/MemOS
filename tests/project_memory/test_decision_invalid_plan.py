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
            dict(change("y", "active"), write_type="create"),
        ]
    }
    result = judge_batch(hub, [event("a", 1)], [event("x", 2), event("y", 3)], isolate_actions=True)
    assert "a" not in result and "reject" in result["x"]
    assert result["y"]["status"] == 0


def test_multiple_retirements_validate_target_type_before_hashing():
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            change("a", "archived", "x"),
            change("b", "archived", "x"),
            dict(change("x", "active", ["bad"]), write_type="overwrite"),
            dict(change("y", "active"), write_type="create"),
        ]
    }
    result = judge_batch(
        hub, [event("a", 1), event("b", 1)], [event("x", 2), event("y", 3)], isolate_actions=True
    )
    assert "reject" in result["x"] and result["y"]["status"] == 0
    assert not {"a", "b"}.intersection(result)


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
    changes = judge_batch(
        hub, [event("a", 1), event("b", 1)], [event(k, 3) for k in "xyz"], isolate_actions=True
    )
    assert all(
        r["id"] != "z"
        for call in hub.write.call_args_list[1:]
        for r in call.args[2]["new_decisions"]
    )
    assert "a" not in changes and "reject" in changes["x"] and "reject" in changes["y"]
    assert changes["b"]["target_id"] == "z" and changes["z"]["write_type"] == "overwrite"


def test_unverified_split_keeps_old_rule_and_independent_create():
    from tests.project_memory import test_decision_retained as partial

    old, new, updates, split = partial._case()
    hub, parts = Mock(), {}
    hub.write.return_value = {
        "actions": [*partial._actions(updates), dict(change("x", "active"), write_type="create")],
        "partial_replacements": [split],
        "retained_verified": {"D1": False},
    }
    changes = judge_batch(hub, [old], [new, event("x", 3)], retained=parts, isolate_actions=True)
    assert not parts and "D1" not in changes and "reject" in changes["D2"]
    assert changes["x"]["status"] == 0


@pytest.mark.parametrize("payload", [None, {}, {"needs_evidence": True}, {"actions": [None]}])
def test_bounded_correction_then_reject(payload):
    hub = Mock()
    hub.write.return_value = payload
    changes = judge_batch(hub, [], [event("x", 3)], isolate_actions=True)
    assert "reject" in changes["x"] and hub.write.call_count == 2


def test_decoding_failure_is_skippable_but_provider_and_programming_failures_are_not():
    from memos.project_memory.judge import ModelOutputError, ModelRequestError

    hub = Mock()
    hub.write.side_effect = ModelOutputError("invalid JSON")
    assert "reject" in judge_batch(hub, [], [event("x", 3)], isolate_actions=True)["x"]
    for failure in (ModelRequestError, TypeError):
        hub.write.side_effect = failure("provider or code fault")
        with pytest.raises(failure):
            judge_batch(hub, [], [event("x", 3)], isolate_actions=True)


def test_isolated_validation_preserves_a_verified_split_during_another_draft_retry():
    from tests.project_memory import test_decision_retained as partial

    old, new, updates, split = partial._case()
    hub, parts = Mock(), {}
    hub.write.side_effect = [
        {
            "actions": [*partial._actions(updates), change("x", "broken")],
            "partial_replacements": [split],
            "retained_verified": {"D1": True},
        },
        {"actions": [dict(change("x", "active"), write_type="create")]},
    ]
    changes = judge_batch(hub, [old], [new, event("x", 3)], retained=parts, isolate_actions=True)
    assert set(changes) == {"D1", "D2", "x"} and parts["R1"]["old_id"] == "D1"
    assert hub.write.call_args.args[2]["new_decisions"] == [event("x", 3)]


@pytest.mark.parametrize("same_batch", [False, True])
def test_one_bad_join_does_not_undo_its_target_or_other_confirmations(same_batch):
    hub = Mock()
    old, new = [event("root", 1)], [event("good", 2), event("bad", 3)]
    actions = [
        change("good", "join", "root"),
        dict(change("bad", "join", "root"), confirmed_content="wrong"),
    ]
    if same_batch:
        new, old = old + new, []
        actions.append(dict(change("root", "active"), write_type="create"))
    hub.write.return_value = {"actions": actions}
    changes = judge_batch(hub, old, new, isolate_actions=True)
    assert "reject" in changes["bad"] and changes["good"] == {"join": "root"}
    assert not same_batch or changes["root"]["status"] == 0
    hub.write.assert_called_once()


def test_historical_amendment_cannot_outlive_a_failed_parent_change():
    from memos.project_memory.decision_plan import independent_plans

    plan = {
        "actions": [
            change("d4.h1", "archived", "x"),
            dict(change("x", "active"), target_mode="fixed"),
            change("d4", "archived", "y"),
            change("y", "active"),
            change("z", "reject"),
        ]
    }
    old = [dict(event("d4", 3), history=[{"id": "d4.h1"}])]
    groups = [keys for _, keys in independent_plans(plan, {"x", "y", "z"}, old)]
    assert len(groups) == 2 and {"x", "y"} in groups


def test_join_cannot_become_an_active_parent_when_validating_the_other_actions():
    hub = Mock()
    hub.write.return_value = {
        "actions": [change("x", "join", "missing"), change("y", "archived", "x")],
    }
    changes = judge_batch(hub, [], [event("x", 3), event("y", 2)], isolate_actions=True)
    assert "reject" in changes["x"] and "reject" in changes["y"]


@pytest.mark.parametrize("bounded", [True, False])
@pytest.mark.parametrize("recover", [True, False])
def test_decision_json_retried_once_across_adapter_and_status(bounded, recover, caplog):
    import json

    from memos.project_memory.entry_budget import guarded
    from memos.project_memory.judge import ModelHub

    malformed = '{"private_field":'
    valid = json.dumps({"actions": [dict(change("x", "active"), write_type="create")]})
    llm = Mock()
    llm.generate.side_effect = [malformed, valid if recover else malformed]
    hub = ModelHub(llm, jev={})

    def judge():
        return judge_batch(hub, [], [event("x", 3)], isolate_actions=True)

    changes = guarded(judge, lambda: None, 120) if bounded else judge()
    assert llm.generate.call_count == 2
    assert "private_field" not in caplog.text and "private_field" not in str(llm.generate.call_args)
    assert ("s4_invalid_action" in caplog.text) == (not recover)
    if recover:
        assert changes["x"]["write_type"] == "create"
    else:
        assert "reject" in changes["x"]


@pytest.mark.parametrize("retries", [1, 2])
def test_guarded_json_repair_shares_action_budget_and_keeps_valid_siblings(
    monkeypatch, retries, caplog
):
    import json

    from memos.project_memory.entry_budget import guarded
    from memos.project_memory.judge import ModelHub

    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", str(retries))
    first = {"actions": [dict(change("x", "active"), write_type="create"), change("y", "broken")]}
    corrected = {"actions": [dict(change("y", "active"), write_type="create")]}
    llm = Mock()
    llm.generate.side_effect = [json.dumps(first), '{"truncated":', json.dumps(corrected)]
    hub = ModelHub(llm, jev={})
    hub.write = Mock(wraps=hub.write)
    x, y = event("x", 2), event("y", 3)
    changes = guarded(lambda: judge_batch(hub, [], [x, y], isolate_actions=True), lambda: None, 120)
    assert llm.generate.call_count == retries + 1
    assert all(call.args[2]["new_decisions"] == [y] for call in hub.write.call_args_list[1:])
    assert changes["x"]["write_type"] == "create"
    assert ("s4_invalid_action" in caplog.text) == (retries == 1)
    if retries == 1:
        assert "reject" in changes["y"]
    else:
        assert changes["y"]["write_type"] == "create"


@pytest.mark.parametrize("bad", ["old_quote", "inherit_from"])
def test_full_rewrite_retry_keeps_pinned_target_and_valid_sibling(bad):
    from tests.project_memory import test_decision_retained as partial

    old, new, updates, split = partial._case()
    new.update(required_target="D1", required_mode="fixed")
    actions = partial._actions(updates)
    split["retained"][0]["old_quote"] = "missing"
    if bad == "inherit_from":
        actions[1].update(updated_content="bad", inherit_from=["D1.s99"])
    full = "Payment APIs use 60 seconds. All other APIs retain 30 seconds."
    hub, retained = Mock(), {}
    hub.write.side_effect = [
        {
            "actions": [*actions, dict(change("x", "active"), write_type="create")],
            "partial_replacements": [split] if bad == "old_quote" else [],
        },
        {
            "actions": [
                actions[0],
                dict(
                    change("D2", "active"),
                    write_type="modify",
                    updated_content=full,
                    inherit_from=["D1"],
                ),
            ],
            "partial_replacements": [],
        },
    ]
    result = judge_batch(
        hub,
        [old],
        [new, event("x", 3)],
        retained=retained,
        isolate_actions=True,
        history_matches={"D2": [{"id": "D1", "relation": "possible_partial_replace"}]},
    )
    assert hub.write.call_count == 2
    _, prompt, data = hub.write.call_args.args
    assert "[user]\n{inputs}" in prompt
    assert data["full_rewrites"] == {"D2": "D1"} and "full_rewrites" in prompt
    assert data["existing_decisions"] == [old] and data["new_decisions"] == [new]
    assert result["x"]["write_type"] == "create" and not retained
    assert result["D1"]["target_id"] == "D2"
    assert result["D2"]["updated_content"] == full and result["D2"]["inherit_from"] == []
    assert result["D2"]["write_type"] == "overwrite" and result["D2"]["target_mode"] == "fixed"


@pytest.mark.parametrize("parent,text", [("b", "wrong"), ("a", " "), ("a", "bad\x00")])
def test_full_rewrite_cannot_switch_parent_or_store_unusable_text(parent, text):
    hub = Mock()
    hub.write.side_effect = [
        {
            "actions": [
                change("a", "archived", "x"),
                dict(change("x", "active"), updated_content="draft", inherit_from=["missing"]),
            ]
        },
        {
            "actions": [
                change(parent, "archived", "x"),
                dict(
                    change("x", "active"),
                    write_type="modify",
                    updated_content=text,
                    inherit_from=[parent],
                ),
            ]
        },
    ]
    result = judge_batch(hub, [event("a", 1), event("b", 1)], [event("x", 2)], isolate_actions=True)
    assert set(result) == {"x"} and "reject" in result["x"]


def test_invalid_parent_on_hot_retry_uses_server_pinned_original():
    new = dict(event("x", 2), required_target="a", required_mode="latest")
    hub = Mock()
    hub.write.side_effect = [
        {"actions": [change("missing", "archived", "x"), change("x", "active")]},
        {
            "actions": [
                change("a", "archived", "x"),
                dict(
                    change("x", "active"),
                    write_type="modify",
                    updated_content="full",
                    inherit_from=["a"],
                ),
            ]
        },
    ]
    result = judge_batch(hub, [event("a", 1)], [new], isolate_actions=True)
    assert hub.write.call_args.args[2]["full_rewrites"] == {"x": "a"}
    assert result["x"]["write_type"] == "overwrite"


@pytest.mark.parametrize("kind", ["overwrite", "modify"])
def test_replace_with_bad_clause_rewrites_only_the_authorized_pair(kind):
    old, new = event("a", 1), event("b", 2)
    hub, dependencies = Mock(), {}
    edge = change("a", "archived", "b")
    hub.write.side_effect = [
        {
            "selection": {"b": "matched", "b:a": "replace:a.c99"},
            "actions": [edge, dict(change("b", "active"), write_type=kind)],
        },
        {
            "actions": [
                edge,
                dict(
                    change("b", "active"),
                    write_type="modify",
                    updated_content="Pool now open Fridays.",
                    inherit_from=["a"],
                ),
            ],
        },
    ]
    result = judge_batch(
        hub,
        [old],
        [new],
        history_matches={"b": [{"id": "a", "pending": True}]},
        dependencies=dependencies,
        isolate_actions=True,
    )
    assert hub.write.call_args.args[2]["full_rewrites"] == {"b": "a"}
    assert dependencies == {"b": ["a"]}
    assert result["b"]["updated_content"] == "Pool now open Fridays."
    assert result["b"]["write_type"] == "overwrite"


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("repair", ["overwrite", "modify"])
def test_overwrite_retry_names_all_conflicts_and_accepts_either_valid_repair(partial, repair):
    hub = Mock()
    edge = change("d0", "archived", "d1")
    action = dict(change("d1", "active"), write_type="overwrite")
    fields = {
        "updated_content": "pool",
        "inherit_from": ["d0"],
        "scope_from": "d0",
        "scope_quote": "pool",
    }
    corrected = action
    if repair == "modify":
        corrected = dict(action, write_type=repair, updated_content="pool", inherit_from=["d0"])
    hub.write.side_effect = [
        {"actions": [edge, {**action, **fields}], "partial_replacements": []},
        {"actions": [edge, corrected], "partial_replacements": []},
    ]
    result = judge_batch(
        hub,
        [event("d0", 1)],
        [event("d1", 2)],
        retained={} if partial else None,
        isolate_actions=True,
    )
    _, prompt, data = hub.write.call_args.args
    error = data["validation_error"]
    assert all(word in error for word in (*fields, "d1", "overwrite", "remove", "modify"))
    assert "full_rewrites" not in data
    assert "A value change for the whole" not in prompt
    assert result["d1"]["write_type"] == repair
    assert result["d1"].get("inherit_from") == ([("d0", 0)] if repair == "modify" else None)


def test_overwrite_never_accepts_rewritten_text_even_on_retry():
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            change("d0", "archived", "d1"),
            dict(change("d1", "active"), write_type="overwrite", updated_content="pool"),
        ]
    }
    result = judge_batch(hub, [event("d0", 1)], [event("d1", 2)], isolate_actions=True)
    assert "d0" not in result and "reject" in result["d1"]
    assert "remove updated_content" in hub.write.call_args.args[2]["validation_error"]


def test_one_correction_identifies_each_malformed_overwrite_in_the_batch():
    first = dict(change("d2", "active"), write_type="overwrite")
    second = dict(change("d3", "active"), write_type="overwrite")
    edges = [change("d0", "archived", "d2"), change("d1", "archived", "d3")]
    hub = Mock()
    hub.write.side_effect = [
        {
            "actions": [
                *edges,
                dict(first, updated_content="first"),
                dict(second, inherit_from=["d1"]),
                dict(change("d4", "active"), write_type="create"),
            ]
        },
        {"actions": [*edges, first, second]},
    ]
    result = judge_batch(
        hub,
        [event("d0", 1), event("d1", 1)],
        [event("d2", 2), event("d3", 2), event("d4", 2)],
        isolate_actions=True,
    )
    feedback = hub.write.call_args.args[2]
    assert [r["id"] for r in feedback["new_decisions"]] == ["d2", "d3"]
    assert "d2: remove updated_content" in feedback["validation_error"]
    assert "d3: remove inherit_from" in feedback["validation_error"]
    assert result["d4"]["write_type"] == "create"
    assert all(result[k]["write_type"] == "overwrite" for k in ("d2", "d3"))


@pytest.mark.parametrize("target", ["a", "latest"])
def test_failed_modify_rewrites_whole_body_without_revalidating_inheritance(target):
    hub = Mock()
    first = dict(
        change("b", "active"), write_type="modify", updated_content="old", inherit_from=["a.s99"]
    )
    hub.write.side_effect = [
        {"actions": [change("a", "archived", "b"), first]},
        {
            "actions": [
                {
                    "id": "b",
                    "target_id": target,
                    "updated_content": "Use pool_v62 for exports.",
                    "inherit_from": ["a.s99"],
                }
            ]
        },
    ]
    result = judge_batch(
        hub,
        [event("a", 1)],
        [event("b", 2)],
        retained={},
        isolate_actions=True,
        history_matches={"b": [{"id": "a", "pending": True}]},
    )
    assert hub.write.call_count == 2
    assert result["a"]["target_id"] == "b"
    assert result["b"]["write_type"] == "overwrite"
    assert result["b"]["updated_content"] == "Use pool_v62 for exports."
    assert result["b"]["inherit_from"] == []


def test_legacy_retry_with_repeated_bad_reference_publishes_replacement():
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            change("a", "archived", "b"),
            dict(
                change("b", "active"),
                write_type="modify",
                updated_content="Export 50 photos",
                inherit_from=["a.s99"],
            ),
        ]
    }
    result = judge_batch(hub, [event("a", 1)], [event("b", 2)], isolate_actions=True)
    assert result["b"]["write_type"] == "overwrite"
    assert result["b"]["updated_content"] == "Export 50 photos"
    assert result["b"]["inherit_from"] == []
