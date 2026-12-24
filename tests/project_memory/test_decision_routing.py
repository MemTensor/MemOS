"""Route only validated Decision pairs and persist the remaining scope."""

from unittest.mock import Mock

import pytest

from memos.project_memory import decision_status as status
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import StaleSnapshot, prepare_merge
from memos.project_memory.judge import Answer, ModelError
from tests.project_memory import test_decision_status as db


setup = db.setup
OLD = "All APIs use a timeout of 30 seconds."
NEW = "Payment APIs now use a timeout of 60 seconds."
REST = "All APIs except payment APIs use a timeout of 30 seconds."


def _partial(old, new):
    return {
        "actions": [db.change(old, "archived", new), db.change(new, "active")],
        "retained_verified": {old: True},
        "partial_replacements": [
            {
                "old_id": old,
                "replaced_by": [new],
                "retained": [
                    {
                        "ref": "R1",
                        "content": REST,
                        "old_quote": OLD,
                        "change_quotes": [{"id": new, "quote": NEW}],
                    }
                ],
            }
        ],
    }


def _event(key, day, content):
    return dict(db.event(key, day), quote=content, content=content)


def test_reject_history_selected_only_for_a_different_draft():
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            db.change("a", "archived", "y"),
            db.change("x", "active"),
            db.change("y", "active"),
        ]
    }
    old = [db.event(i, 1) for i in "ab"]
    new = [db.event(i, 2) for i in "xy"]
    changes = status.judge_batch(
        hub, old, new, history_matches={"x": [{"id": "a"}], "y": [{"id": "b"}]}
    )
    assert changes["x"]["status"] == 0 and "reject" in changes["y"] and "a" not in changes


def test_displaced_conflict_stays_with_archived_rule_after_a_split():
    hub = Mock()
    hub.judge.return_value = {"a": Answer("a", "yes")}
    response = _partial("a", "x")
    response["actions"].append(db.change("conflict", "conflict", "R1"))
    hub.write.return_value = response
    conflict = dict(db.event("conflict", 1, 2), parent_decision_id="a")
    old = [_event("a", 1, OLD), conflict]
    new = [_event("x", 2, NEW)]
    parts = {}
    changes = status.judge_batch(hub, old, new, retained=parts)
    assert parts["R1"]["old_id"] == "a"
    assert set(changes) == {"a", "x"}
    hub.write.assert_called_once()


def test_no_history_still_judges_every_incoming_decision_together():
    hub = Mock()
    new = [_event("d0", 1, OLD), _event("d1", 2, NEW)]
    hub.write.return_value = _partial("d0", "d1")
    hub.judge.return_value = {"d0": Answer("d0", "yes")}
    parts = {}
    changes = status._route(hub, [], new, None, parts)
    assert changes["d0"]["status"] == 1 and changes["d1"]["status"] == 0
    assert parts["R1"]["content"] == REST
    hub.write.assert_called_once()
    scope, _, payload = hub.write.call_args.args
    assert scope == "dec.status" and payload["new_decisions"] == new
    assert payload["existing_decisions"] == []
    hub.judge.assert_not_called()


def test_selected_history_and_all_new_share_one_status_call():
    hub = Mock()
    old = [_event("a", 1, "Keep audit logs."), _event("b", 1, "Publish on Friday.")]
    new = [_event("x", 2, OLD), _event("y", 3, NEW), _event("z", 4, "Keep logs for one year.")]
    hub.judge.side_effect = [
        {
            "x": Answer("x", "none"),
            "x:b": Answer("x:b", "none"),
            "z": Answer("z", "matched"),
            "z:a": Answer("z:a", "update:a.c1"),
        },
        {"x": Answer("x", "yes")},
    ]
    response = _partial("x", "y")
    response["actions"].extend(
        [
            db.change("a", "archived", "z"),
            dict(
                db.change("z", "active"),
                updated_content="Keep audit logs for one year.",
                inherit_from=["a"],
            ),
        ]
    )
    hub.write.return_value = response
    parts = {}
    changes = status._route(hub, old, new, {"x": ["b"], "y": [], "z": ["a"]}, parts)
    assert set(changes) == set("axyz") and parts["R1"]["content"] == REST
    scope, state, questions = hub.judge.call_args_list[0].args
    assert scope == "dec.select" and set(questions) == {"x", "x:b", "z", "z:a"}
    assert [row["id"] for row in state["incoming"]] == ["x", "z"]
    hub.write.assert_called_once()
    scope, prompt, payload = hub.write.call_args.args
    assert scope == "dec.status" and payload["new_decisions"] == new
    assert payload["existing_decisions"] == [old[0]]
    assert set(payload["history_matches"]) == {"z"}
    assert "related_new" not in prompt and "across groups" not in prompt


def test_no_historical_match_does_not_skip_status():
    hub = Mock()
    hub.judge.return_value = {"x": Answer("x", "none"), "x:a": Answer("x:a", "none")}
    hub.write.return_value = {"actions": [db.change("x", "active")]}
    new = [_event("x", 2, NEW)]
    status._route(hub, [_event("a", 1, "Keep logs.")], new, None, None)
    hub.judge.assert_called_once()
    hub.write.assert_called_once()
    _, _, payload = hub.write.call_args.args
    assert payload["existing_decisions"] == [] and payload["new_decisions"] == new


def test_late_event_cannot_restore_previously_retired_scope():
    hub = Mock()
    old = dict(db.event("a", 1), effective_time=db.event("", 3)["chat_time"])
    hub.write.return_value = {
        "partial_replacements": [],
        "actions": [db.change("a", "archived", "x"), db.change("x", "active")],
    }
    changes = status.judge_batch(hub, [old], [db.event("x", 2)], retained={})
    assert changes and all("reject" in change for change in changes.values())
    assert "older event" in hub.write.call_args.args[2]["validation_error"]


def test_real_store_judges_first_add_then_selects_history_and_skips_replay(setup, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "8")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "true")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "true")
    store, _, _, _, space, _ = setup
    hub = Mock()

    def screen(scope, state, questions):
        assert scope == "dec.select"
        (draft,) = state["incoming"]
        assert draft["candidates"] == ["d0"]
        return {"d1": Answer("", "matched"), "d1:d0": Answer("", "partial:d0.c1")}

    def embed(texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    def prepare(plan):
        return index_changeset(prepare_merge(hub, plan, store=store, embedder=embed), embed, 3)

    hub.judge.side_effect = screen
    hub.write.return_value = {"actions": [db.change("d0", "active")]}
    first = prepare(db.stage(store, space, "first", 1, OLD))
    hub.judge.assert_not_called()
    hub.write.assert_called_once()
    assert hub.write.call_args.args[0] == "dec.status"
    assert next(iter(first["decision_batch"]["rows"].values()))["extra"]["status_route"] == "review"
    db.commit(store, first)
    hub.reset_mock()
    hub.write.return_value = _partial("d0", "d1")
    plan = db.stage(store, space, "second", 2, NEW)
    changes = prepare(plan)
    hub.write.assert_called_once()
    _, prompt, payload = hub.write.call_args.args
    assert "partial_replacements" in prompt
    assert payload["history_matches"]["d1"][0]["relation"] == "possible_partial_replace"
    db.commit(store, changes)
    with store.transaction(readonly=True) as cur:
        saved = status._read(cur, space, list(first["decision_batch"]["rows"]))
        assert {r["content"]: r["status"] for r in saved} == {NEW: 0, REST: 0, OLD: 1}
        rest = next(r for r in saved if r["content"] == REST)
        assert status._statement(rest)["previous_changes"] == [NEW]
        assert rest["quote"] == OLD
    hub.reset_mock()
    replay = prepare_merge(hub, plan, store=store, embedder=embed)
    assert replay["decision_batch"]["updates"] == {}
    hub.judge.assert_not_called()
    hub.write.assert_not_called()


def test_invalid_partial_plan_retries_once_without_committing_partial_state():
    hub = Mock()
    hub.judge.return_value = {"a": Answer("a", "yes")}
    incomplete = {"actions": [db.change("a", "archived", "x"), db.change("x", "active")]}
    hub.write.side_effect = [incomplete, _partial("a", "x")]
    parts = {}
    status.judge_batch(hub, [_event("a", 1, OLD)], [_event("x", 2, NEW)], retained=parts)
    assert set(parts) == {"R1"}
    assert hub.write.call_count == 2
    assert "partial_replacements" in hub.write.call_args.args[2]["validation_error"]
    assert "Correct the previous validation error" in hub.write.call_args.args[1]
    assert '"partial_replacements":[]' in hub.write.call_args.args[1]


def test_retry_preserves_split_after_mixed_replacement_actions():
    hub = Mock()
    mixed = _partial("a", "x")
    mixed["actions"][1].update(updated_content=NEW, inherit_from=[])
    hub.write.side_effect = [mixed, _partial("a", "x")]
    parts = {}
    status.judge_batch(hub, [_event("a", 1, OLD)], [_event("x", 2, NEW)], retained=parts)
    assert set(parts) == {"R1"}
    assert "keep the split" in hub.write.call_args.args[1]
    assert "each split old_id mapped to true" in hub.write.call_args.args[1]


def test_retry_retires_the_objection_that_proposed_the_winning_value():
    hub = Mock()
    old = [db.event("a", 1), dict(db.event("b", 2, 2), parent_decision_id="a")]
    common = [db.change("a", "archived", "x"), db.change("x", "active")]
    hub.write.side_effect = [
        {"actions": [*common, {"id": "b", "action": "join", "target_id": "x"}]},
        {"actions": [*common, db.change("b", "archived", "x")]},
    ]
    changes = status.judge_batch(hub, old, [db.event("x", 3)])
    assert changes["b"]["status"] == status.ARCHIVED
    assert "winning value" in hub.write.call_args.args[1]


def test_evidence_deduplication_is_lossless():
    new = [dict(db.event(key, 1), source_message="One original message") for key in ("a", "b")]
    compact = status._shared_sources(new)
    assert len(compact["sources"]) == 1
    for record, original in zip(compact["new_decisions"], new, strict=True):
        assert compact["sources"][record["source_ref"]] == original["source_message"]


def _same_batch_plan(setup, monkeypatch, select, old, new):
    from copy import deepcopy

    from memos.project_memory.add_store import json_value
    from tests.project_memory.helpers import insert_message

    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "true")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", str(select))
    store, _, _, tenant, space, _ = setup
    plan = db.stage(store, space, "both", 1, old)
    ep = plan.pop("staging_episode")
    first = ep["drafts"][0]
    second = deepcopy(first)
    second.update(draft_id="later", quote=new, content=new, chat_time=db.event("x", 2)["chat_time"])
    second["source_refs"][0].update(message_id="later", end=len(new))
    ep["drafts"].append(second)
    with store.transaction() as cur:
        insert_message(cur, tenant, "both", "later", 2, "user", new)
        cur.execute("UPDATE episodes SET message_seq_end=2 WHERE id='both'")
        cur.execute(
            "UPDATE add_jobs SET drafts=%s WHERE episode_id='both'", (json_value(ep["drafts"]),)
        )
    ep = store.load_episode("both")
    plan["staging"] = None
    topic = {
        "id": "api",
        "space_id": space,
        "version": None,
        "topic_name": "API",
        "topic_summary": old,
        "topic_description": "",
    }
    plan["assignments"] = [{"topic": topic, "episodes": [ep]}]
    return store, plan


@pytest.mark.parametrize("select", [False, True])
def test_same_batch_scope_is_verified_and_persists_once(setup, monkeypatch, select):
    subject = "During peak hours, payment APIs"
    old = subject + " time out after 30 seconds."
    new = "Change it to 60 seconds."
    store, plan = _same_batch_plan(setup, monkeypatch, select, old, new)
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            db.change("d0", "archived", "d1"),
            dict(db.change("d1", "active"), scope_from="d0", scope_quote=subject),
        ],
        "partial_replacements": [],
    }
    changes = prepare_merge(hub, plan, store=store)
    target = next(r for r in changes["decision_batch"]["rows"].values() if r["quote"] == new)
    assert target["extra"]["scope_quote"] == subject
    target["extra"]["scope_quote"] = "Every night"
    target["content"] = "[Scope: Every night] " + new
    with pytest.raises(StaleSnapshot, match="inherited scope"):
        db.commit(store, changes)
    changes = prepare_merge(hub, plan, store=store)
    db.commit(store, changes)
    db.commit(store, changes)
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE entry_type='decision' ORDER BY chat_time")
        first, second = cur.fetchall()
    assert first["status"] == 1 and first["parent_decision_id"] == second["id"]
    assert second["status"] == 0 and second["content"] == f"[Scope: {subject}] {new}"
    assert second["extra"]["scope_from"] == first["id"]
    assert second["extra"]["sources"][0]["quote"] == new


@pytest.mark.parametrize("case", ["same_time", "invented", "unrelated"])
def test_same_batch_scope_requires_earlier_replaced_source(case):
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            db.change("a", "active") if case == "unrelated" else db.change("a", "archived", "b"),
            dict(
                db.change("b", "active"),
                scope_from="a",
                scope_quote="missing" if case == "invented" else "APIs",
            ),
        ]
    }
    new = [_event("a", 1, OLD), _event("b", 1 if case == "same_time" else 2, NEW)]
    changes = status.judge_batch(hub, [], new)
    assert changes["b"]["scope_omitted"] is True


@pytest.mark.parametrize("select", [False, True])
def test_same_batch_split_persists_both_sides_and_replays(setup, monkeypatch, select):
    store, plan = _same_batch_plan(setup, monkeypatch, select, OLD, NEW)
    hub = Mock()

    hub.write.return_value = _partial("d0", "d1")
    changes = prepare_merge(hub, plan, store=store)
    topic_ids = db.commit(store, changes)["topic_ids"]
    db.commit(store, changes)
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE entry_type='decision'")
        rows = cur.fetchall()
    assert len(rows) == 3 and all(row["topic_ids"] == topic_ids for row in rows)
    saved = {r["content"]: r for r in rows}
    assert {k: v["status"] for k, v in saved.items()} == {OLD: 1, NEW: 0, REST: 0}
    assert saved[OLD]["parent_decision_id"] == saved[NEW]["id"]
    assert saved[OLD]["extra"]["partial_replacement"]["retained_ids"] == [saved[REST]["id"]]
    retained = saved[REST]["extra"]
    assert retained["retained_from"] == saved[OLD]["id"]
    assert retained["sources"][0]["quote"] == OLD
    assert retained["change_quotes"][0]["source"]["quote"] == NEW
    assert retained["retained_history"][0]["old_version"] == saved[OLD]["version"]


@pytest.mark.parametrize("day", [1, 2])
def test_split_needs_a_later_incoming_replacement(day):
    hub = Mock()
    hub.write.return_value = _partial("a", "b")
    changes = status.judge_batch(hub, [], [_event("a", 2, OLD), _event("b", day, NEW)], retained={})
    assert changes and all("reject" in change for change in changes.values())
    assert "later" in hub.write.call_args.args[2]["validation_error"]


@pytest.mark.parametrize("mode", ["missing", "partial", "timeout", "malformed", "open"])
def test_status_screens_its_own_candidates_in_one_generation(mode):
    from memos.project_memory.judge import ModelHub
    from tests.project_memory.test_model_hub import FakeJev, FakeLLM

    old = [_event("a", 1, OLD), _event("b", 1, "Keep logs.")]
    new = [_event("x", 2, NEW)]
    reply = _partial("a", "x")
    reply["selection"] = {"x": "matched", "x:a": "partial:a.c1"}
    llm = FakeLLM(reply)
    jev = FakeJev(error=ModelError("timeout") if mode == "timeout" else None)
    backends = {"missing": {}, "partial": {"topic": jev}}.get(mode, {"merge.decision": jev})
    hub = ModelHub(llm, backends)
    if mode == "open":
        hub._breakers.open = Mock(return_value=True)
    deps = {}
    parts = {}
    changes = status._route(hub, old, new, {"x": ["a", "b"]}, parts, deps)
    assert deps == {"x": ["a"]} and changes["a"]["status"] == 1
    assert parts["R1"]["content"] == REST
    assert len(llm.calls) == 1 and "history_candidates" in str(llm.calls[0])
    system = llm.calls[0][0]["content"]
    assert "missing entry" not in system
    assert "history_matches and selection" in system
    assert len(jev.calls) == int(mode in ("timeout", "malformed"))


def test_inline_selection_cannot_grant_other_candidates():
    hub = Mock()
    hub.judge.side_effect = ModelError("down")
    hub.write.return_value = {
        "selection": {"x": "matched", "x:b": "replace:b.c1"},
        "actions": [db.change("b", "archived", "x"), db.change("x", "active")],
    }
    updates = status._route(
        hub,
        [_event("a", 1, OLD), _event("b", 1, OLD)],
        [_event("x", 2, NEW)],
        {"x": ["a"]},
        None,
    )
    assert "reject" in updates["x"] and "b" not in updates
    hub.judge.assert_called_once()
    assert hub.write.call_count == 2


def test_inline_status_checkpoint_preserves_matches_and_draft_boundaries():
    from memos.project_memory.entry_checkpoint import checkpoints

    saved = {}
    old = [_event("a", 1, OLD), _event("b", 1, "Keep logs.")]
    hub = Mock()
    hub.judge.side_effect = ModelError("down")
    hub.write.return_value = {
        "selection": {"x": "matched", "x:a": "conflict:a.c1"},
        "actions": [db.change("x", "conflict", "a")],
    }
    for _ in range(2):
        deps = {}
        with checkpoints(saved, saved.update):
            status._route(hub, old, [_event("x", 2, NEW)], {"x": ["a", "b"]}, None, deps)
        assert deps == {"x": ["a"]}
    hub.write.assert_called_once()
    with checkpoints(saved, saved.update):
        updates = status._route(hub, old, [_event("x", 2, NEW)], {"x": ["b"]}, None, {})
        assert "reject" in updates["x"]
