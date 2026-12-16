"""Route only validated Decision pairs and persist the remaining scope."""

from unittest.mock import Mock

import pytest

from memos.project_memory import decision_status as status
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import prepare_merge
from memos.project_memory.judge import Answer, ModelError
from tests.project_memory import test_decision_status as db


setup = db.setup
OLD = "All APIs use a timeout of 30 seconds."
NEW = "Payment APIs now use a timeout of 60 seconds."
REST = "All APIs except payment APIs use a timeout of 30 seconds."


def _group(old, new):
    return {
        "old_ids": [old],
        "new_ids": [new],
        "matches": [{"new_id": new, "old": [{"id": old}], "related_new": []}],
    }


def _partial(old, new):
    return {
        "updates": [db.change(old, 1, new), db.change(new, 0)],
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


def test_reject_cross_group_updates_and_unlinked_pairs():
    hub = Mock()
    hub.write.return_value = {
        "updates": [db.change("a", 1, "y"), db.change("x", 0), db.change("y", 0)]
    }
    old = [db.event(i, 1) for i in "ab"]
    new = [db.event(i, 2) for i in "xy"]
    with pytest.raises(ModelError, match="unselected"):
        status.judge_batch(hub, old, new, groups=[_group("a", "x"), _group("b", "y")])


def test_displaced_conflict_can_follow_only_the_correct_retained_scope():
    hub = Mock()
    response = _partial("a", "x")
    response["updates"].append(db.change("conflict", 2, "R1"))
    hub.write.return_value = response
    conflict = dict(db.event("conflict", 1, 2), parent_decision_id="a")
    old = [_event("a", 1, OLD), conflict]
    new = [_event("x", 2, NEW)]
    parts = {}
    changes = status.judge_batch(hub, old, new, retained=parts)
    assert parts[changes["conflict"]["target_id"]]["old_id"] == "a"
    conflict["parent_decision_id"] = "b"
    with pytest.raises(ModelError, match="displaced"):
        status.judge_batch(hub, old, new, retained={})


def test_batch_splitting_preserves_whole_groups_and_scopes_refs(monkeypatch):
    old = [_event(i, 1, OLD) for i in "ab"]
    new = [_event(i, 2, NEW) for i in "xyz"]
    hub = Mock()
    groups = [_group("a", "x"), _group("b", "y")]
    monkeypatch.setattr(status, "select_decisions", lambda *_: (["z"], groups))
    monkeypatch.setattr(status, "_REVIEW_CHARS", 1)
    hub.write.side_effect = [_partial("a", "x"), _partial("b", "y")]
    parts = {}
    changes, direct = status._route(hub, old, new, None, parts)
    assert set(changes) == set("abxyz")
    assert direct == {"z"} and len(parts) == 2
    assert [call.args[2]["groups"] for call in hub.write.call_args_list] == [[g] for g in groups]


def test_late_event_cannot_restore_previously_retired_scope():
    hub = Mock()
    old = dict(db.event("a", 1), effective_time=db.event("", 3)["chat_time"])
    hub.write.return_value = {
        "partial_replacements": [],
        "updates": [db.change("a", 1, "x"), db.change("x", 0)],
    }
    with pytest.raises(ModelError, match="older event"):
        status.judge_batch(hub, [old], [db.event("x", 2)], retained={})


def test_real_store_select_skip_then_partial_and_replay(setup, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "all")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "8")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "true")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "true")
    store, _, _, _, space, _ = setup
    hub = Mock()

    def screen(scope, state, questions):
        assert scope == "dec.select"
        (draft,) = state["incoming"]
        if not state["history"]:
            assert draft["candidates"] == []
            return {"d0": Answer("", "independent")}
        assert draft["candidates"] == ["d0"]
        return {"d1": Answer("", "review"), "d1:d0": Answer("", "partial:d0.c1")}

    def embed(texts):
        return [[1.0, 0.0, 0.0] for _ in texts]

    def prepare(plan):
        return index_changeset(prepare_merge(hub, plan, store=store, embedder=embed), embed, 3)

    hub.judge.side_effect = screen
    first = prepare(db.stage(store, space, "first", 1, OLD))
    hub.write.assert_not_called()
    db.commit(store, first)
    hub.write.return_value = _partial("d0", "d1")
    plan = db.stage(store, space, "second", 2, NEW)
    changes = prepare(plan)
    hub.write.assert_called_once()
    _, prompt, payload = hub.write.call_args.args
    assert "partial_replacements" in prompt
    assert payload["groups"][0]["matches"][0]["old"][0]["relation"] == "possible_partial_replace"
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
    incomplete = {"updates": [db.change("a", 1, "x"), db.change("x", 0)]}
    hub.write.side_effect = [incomplete, _partial("a", "x")]
    parts = {}
    status.judge_batch(hub, [_event("a", 1, OLD)], [_event("x", 2, NEW)], retained=parts)
    assert set(parts) == {"R1"}
    assert hub.write.call_count == 2
    assert "partial_replacements" in hub.write.call_args.args[2]["validation_error"]
    assert "Correct the previous validation error" in hub.write.call_args.args[1]
    assert '"partial_replacements":[]' in hub.write.call_args.args[1]


def test_evidence_deduplication_is_lossless():
    new = [dict(db.event(key, 1), source_message="One original message") for key in ("a", "b")]
    compact = status._shared_sources(new)
    assert len(compact["sources"]) == 1
    for record, original in zip(compact["new_decisions"], new, strict=True):
        assert compact["sources"][record["source_ref"]] == original["source_message"]
