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
def test_repair_only_bad_item_and_skip_exhausted_action(setup, monkeypatch, bad, repair, caplog):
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
    assert calls == [["valid", "invalid"], ["invalid"]]
    accepted = repair
    assert bool(changes["draft_entries"]["later"]["entries"]) == accepted
    assert len([r for r in caplog.records if "s4_invalid_action" in r.message]) == int(not accepted)
    db.commit(store, changes)
    assert set(fetch(store)) == ({"valid", "invalid"} if repair else {"valid"})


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
    receipt = db.commit(store, changes)
    assert receipt["failed_decisions"] == {"base": "DECISION_VALIDATION_FAILED"}
    assert not fetch(store)


@pytest.mark.parametrize("target", ["d0", "latest"])
def test_direct_overwrite_needs_only_the_target_and_preserves_history(setup, target):
    store, _, _, _, space, _ = setup
    db.commit(store, prepare(store, db.stage(store, space, "seed", 1, "Export 44 photos")))
    hub = Mock()
    hub.write.return_value = {
        "actions": [{"id": "d1", "write_type": "overwrite", "target_id": target}]
    }
    changes = prepare_merge(hub, db.stage(store, space, "new", 2, "Export 62 photos"), store=store)
    hub.write.assert_called_once()
    db.commit(store, changes)
    rows = fetch(store)
    assert rows["Export 62 photos"]["status"] == 0
    assert rows["Export 44 photos"]["parent_decision_id"] == rows["Export 62 photos"]["id"]


def test_exhausted_rewrite_leaves_original_untouched(setup):
    store, _, _, _, space, _ = setup
    db.commit(store, prepare(store, db.stage(store, space, "seed", 1, "Export 44 photos")))
    hub = Mock()
    hub.write.side_effect = [
        {
            "actions": [
                db.change("d0", "archived", "d1"),
                dict(
                    db.change("d1", "active"),
                    write_type="modify",
                    updated_content="invalid",
                    inherit_from=["d0.s99"],
                ),
            ],
            "partial_replacements": [],
        },
        {"actions": []},
    ]
    changes = prepare_merge(hub, db.stage(store, space, "new", 2, "Export 62 photos"), store=store)
    assert hub.write.call_count == 2
    db.commit(store, changes)
    rows = fetch(store)
    assert list(rows) == ["Export 44 photos"]
    assert rows["Export 44 photos"]["status"] == 0


def test_full_rewrite_can_arrive_after_a_newer_revision(setup):
    from tests.project_memory.test_decision_overwrite import overwrite

    store, _, _, _, space, _ = setup
    db.commit(store, prepare(store, db.stage(store, space, "seed", 1, "Limit 44")))
    hub = Mock()
    hub.write.side_effect = [
        {
            "actions": [
                db.change("d0", "archived", "d1"),
                dict(
                    db.change("d1", "active"),
                    write_type="modify",
                    updated_content="Limit 62",
                    inherit_from=["d0.s99"],
                ),
            ]
        },
        {"actions": [{"id": "d1", "target_id": "d0", "updated_content": "Limit 62"}]},
    ]
    older = prepare_merge(hub, db.stage(store, space, "earlier", 2, "Set 62"), store=store)
    db.commit(store, prepare(store, db.stage(store, space, "latest", 3, "Limit 72"), overwrite))
    assert not db.commit(store, older).get("entries_failed")
    rows = fetch(store)
    assert rows["Limit 62"]["status"] == 1
    assert rows["Limit 62"]["parent_decision_id"] == rows["Limit 72"]["id"]
    assert rows["Limit 72"]["status"] == 0
