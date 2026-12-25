"""S4 action repair, isolation, and prompt context with real storage."""

from unittest.mock import Mock

import pytest

from memos.project_memory.add_merge import prepare_merge
from tests.project_memory import test_decision_status as db
from tests.project_memory.test_decision_routing import _same_batch_plan
from tests.project_memory.test_decision_s4_targets import create, fetch, modify, prepare, root_of


setup = db.setup


@pytest.mark.parametrize("write", [None, "", " ", "missing"])
def test_blank_write_defaults_to_modify_with_versioning(setup, write):
    store, _, _, _, space, _ = setup
    seed = prepare(store, db.stage(store, space, "base", 1, "base"))
    db.commit(store, seed)

    def reply(old, key):
        before, change = modify(old, key)
        if write == "missing":
            del change["write_type"]
        else:
            change["write_type"] = write
        return [before, change]

    replacement = prepare(store, db.stage(store, space, "edit", 2, "edited"), reply)
    key = root_of(replacement)
    assert replacement["draft_entries"]["edit"]["modifications"] == {key: key}
    db.commit(store, replacement)
    assert fetch(store)["edited"]["extra"]["item_version"] == 2


@pytest.mark.parametrize(
    "bad", ["bad_type", "bad_target", "missing_type", "join", "missing_action"]
)
@pytest.mark.parametrize("repair", [False, True])
def test_repair_only_bad_item_or_discard_and_keep_create(setup, monkeypatch, bad, repair, caplog):
    store, plan = _same_batch_plan(setup, monkeypatch, False, "valid", "invalid")
    hub = Mock()
    calls = []

    def answer(scope, prompt, inputs):
        rows = inputs["new_decisions"]
        calls.append([r["content"] for r in rows])
        actions = []
        for r in rows:
            key = r["id"]
            if r["content"] == "valid" or (repair and len(calls) == 2):
                actions.extend(create([], key))
            elif bad == "bad_type":
                actions.append(dict(db.change(key, "active"), write_type="update"))
            elif bad == "bad_target":
                actions.append(db.change(key, "conflict", "unknown"))
            elif bad == "missing_type":
                actions.append(db.change(key, "active"))
            elif bad == "join":
                actions.append(db.change(key, "join", "unknown"))
        return {"actions": actions, "partial_replacements": []}

    hub.write.side_effect = answer
    changes = prepare_merge(hub, plan, store=store)
    assert calls == [["valid", "invalid"]] + ([] if bad == "join" else [["invalid"]])
    accepted = repair and bad != "join"
    assert bool(changes["draft_entries"]["later"]["entries"]) == accepted
    assert len([r for r in caplog.records if "s4_invalid_action" in r.message]) == int(not accepted)
    db.commit(store, changes)
    assert set(fetch(store)) == ({"valid", "invalid"} if accepted else {"valid"})


@pytest.mark.parametrize("retries", [0, 2])
def test_repair_count_configurable(setup, monkeypatch, retries):
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", str(retries))
    store, _, _, _, space, _ = setup
    plan = db.stage(store, space, "base", 1, "base")
    hub = Mock()
    hub.write.return_value = {"actions": [dict(db.change("d0", "active"), write_type="invalid")]}
    changes = prepare_merge(hub, plan, store=store)
    assert hub.write.call_count == retries + 1
    assert changes["draft_entries"]["base"]["entries"] == []
