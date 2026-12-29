"""Rule-controlled replacement, objection and interleaving tests."""

import pytest

from tests.project_memory import test_decision_status as db
from tests.project_memory.test_decision_overwrite import overwrite
from tests.project_memory.test_decision_s4_targets import fetch, modify, prepare, root_of


setup = db.setup


def test_concurrent_overwrite_unifies_multiple_heads_and_earlier_history(setup):
    store, _, _, _, space, _ = setup
    for i in (1, 2):
        db.commit(store, prepare(store, db.stage(store, space, str(i), i, str(i))))

    def combine(old, key):
        return [
            *(db.change(r["id"], "archived", key) for r in old),
            dict(db.change(key, "active"), write_type="overwrite"),
        ]

    combined = prepare(store, db.stage(store, space, "combined", 5, "combined"), combine)
    earlier = prepare(store, db.stage(store, space, "earlier", 3, "earlier"), overwrite)
    db.commit(store, earlier)
    assert not db.commit(store, combined).get("entries_failed")
    rows = fetch(store)
    assert sorted(r["status"] for r in rows.values()) == [0, 1, 1, 1]
    assert all(
        r["parent_decision_id"] == root_of(combined) for k, r in rows.items() if k != "combined"
    )


def test_message_order_can_keep_prepared_overwrite_in_history(setup):
    store, _, _, _, space, _ = setup
    seed = db.stage(store, space, "seed", 1, "latest")
    prior = db.stage(store, space, "prior", 1, "older")
    for seq, plan in [(8, seed), (3, prior)]:
        plan["staging_episode"]["conversation_id"] = "same"
        plan["staging_episode"]["drafts"][0]["message_seq"] = seq
    db.commit(store, prepare(store, seed))
    db.commit(store, prepare(store, prior, overwrite))
    rows = fetch(store)
    assert rows["latest"]["status"] == 0 and rows["older"]["status"] == 1
    assert rows["older"]["parent_decision_id"] == rows["latest"]["id"]


@pytest.mark.parametrize("replace", [modify, overwrite])
@pytest.mark.parametrize("first", ["objection", "replacement"])
def test_objection_and_replacement_never_queue_each_other(setup, replace, first):
    store, _, _, _, space, _ = setup
    db.commit(store, prepare(store, db.stage(store, space, "seed", 1, "seed")))
    replacement = prepare(store, db.stage(store, space, "new", 2, "new"), replace)
    objection = prepare(
        store,
        db.stage(store, space, "appeal", 3, "appeal"),
        lambda old, key: [db.change(key, "conflict", old[0]["id"])],
    )
    for change in [objection, replacement] if first == "objection" else [replacement, objection]:
        assert not db.commit(store, change).get("entries_failed")
    rows = fetch(store)
    assert rows["appeal"]["status"] == 2
    assert rows["appeal"]["parent_decision_id"] == rows["seed"]["id"]
    assert rows["seed"]["parent_decision_id"] == root_of(replacement)


@pytest.mark.parametrize("kind", ["overwrite", "modify"])
@pytest.mark.parametrize("winner", [modify, overwrite])
def test_explicit_history_alias_writes_only_the_selected_revision(setup, kind, winner):
    store, _, _, _, space, _ = setup
    seed = prepare(store, db.stage(store, space, "seed", 1, "Export limit 1"))
    db.commit(store, seed)
    active = prepare(store, db.stage(store, space, "active", 2, "Export limit 10"), winner)
    db.commit(store, active)

    def target(old, key):
        (prior,) = old[0]["history"]
        edge = db.change(prior["id"], "archived", key)
        change = dict(db.change(key, "active"), write_type=kind, target_mode="fixed")
        if kind == "modify":
            change.update(updated_content="Export limit 3", inherit_from=[prior["id"]])
        return [edge, change]

    edit = prepare(
        store,
        db.stage(store, space, "edit", 3, "Correction to the January 1 rule: Export limit 3"),
        target,
    )
    assert not db.commit(store, edit).get("entries_failed")
    with store.transaction() as cur:
        cur.execute("SELECT * FROM project_entries WHERE entry_type='decision'")
        rows = {r["id"]: r for r in cur.fetchall()}
    assert (
        rows[root_of(active)]["status"] == 0
        and rows[root_of(active)]["content"] == "Export limit 10"
    )
    row = rows[root_of(edit)]
    assert row["status"] == 1 and row["parent_decision_id"] == root_of(active)
    assert rows[root_of(seed)]["status"] == 1 and row["extra"]["supersedes"] == [root_of(seed)]
    if kind == "modify":
        assert row["extra"]["sources"][-1]["quote"] == "Export limit 1"


def test_ambiguous_historical_selection_cannot_guess_between_same_rule_revisions(setup):
    from unittest.mock import Mock

    from memos.project_memory.add_merge import prepare_merge

    store, _, _, _, space, _ = setup
    for i, text in enumerate(["Old rule", "Old rule", "New rule"], 1):
        plan = db.stage(store, space, str(i), i, text)
        db.commit(store, prepare(store, plan, overwrite) if i > 1 else prepare(store, plan))
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            db.change("d0.h1", "archived", "d1"),
            dict(db.change("d1", "active"), write_type="modify", target_mode="fixed"),
        ],
        "partial_replacements": [],
    }
    plan = db.stage(store, space, "edit", 5, "Correct the old rule")
    changes = prepare_merge(hub, plan, store=store)
    assert hub.write.call_count == 2 and not changes["draft_entries"]["edit"]["entries"]
    db.commit(store, changes)
    assert fetch(store)["New rule"]["status"] == 0


def test_overlapping_fixed_history_edits_rejudge_only_the_new_revision(setup, monkeypatch):
    from unittest.mock import Mock

    from memos.project_memory.add_merge import prepare_merge

    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    store, _, _, _, space, _ = setup
    db.commit(store, prepare(store, db.stage(store, space, "seed", 1, "Old limit: 1")))
    live = prepare(store, db.stage(store, space, "live", 2, "New limit: 10"), overwrite)
    db.commit(store, live)

    def fix(old, key):
        alias = old[0]["history"][0]["id"]
        return [
            db.change(alias, "archived", key),
            dict(db.change(key, "active"), write_type="modify", target_mode="fixed"),
        ]

    later = db.stage(store, space, "later", 4, "Old limit: 4")
    waiting = prepare(store, later, fix)
    first = prepare(store, db.stage(store, space, "first", 3, "Old limit: 3"), fix)
    db.commit(store, first)
    (failure,) = db.commit(store, waiting)["entries_failed"]
    assert failure["roots"] == [root_of(first)]
    later["staging_episode"]["drafts"][0]["decision_edit"] = failure["decision_edit"]
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "true")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "3")
    hub = Mock()

    def retry(scope, prompt, inputs):
        (revised,) = inputs["existing_decisions"]
        (incoming,) = inputs["new_decisions"]
        assert revised["content"] == "Old limit: 3"
        assert incoming["required_target"] == revised["id"]
        return {"actions": modify([revised], incoming["id"]), "partial_replacements": []}

    hub.write.side_effect = retry
    changes = prepare_merge(hub, later, store=store)
    hub.judge.assert_not_called()
    hub.write.assert_called_once()
    with store.transaction() as cur:
        assert not db.commit_changeset(cur, "later", changes, key="later:2").get("entries_failed")
    assert fetch(store)["Old limit: 4"]["parent_decision_id"] == root_of(live)
    assert fetch(store)["New limit: 10"]["status"] == 0


@pytest.mark.parametrize("preexisting", [True, False])
def test_ruling_closes_also_a_vote_committed_during_judgment(setup, preexisting):
    store, _, _, _, space, _ = setup
    db.commit(store, prepare(store, db.stage(store, space, "seed", 1, "Limit 60 seconds")))

    def oppose(old, key):
        return [{"id": key, "action": "conflict", "target_id": old[0]["id"]}]

    if preexisting:
        db.commit(
            store, prepare(store, db.stage(store, space, "bob", 2, "Limit 90 seconds"), oppose)
        )
    ruling = prepare(
        store,
        db.stage(store, space, "final", 4, "Agreed on 90 seconds"),
        lambda old, key: [{"id": key, "action": "overwrite", "target_id": old[0]["id"]}],
    )
    db.commit(store, prepare(store, db.stage(store, space, "carol", 3, "Limit 75 seconds"), oppose))
    assert not db.commit(store, ruling).get("entries_failed")
    *previous, final = fetch(store).values()
    assert len(previous) == 2 + preexisting
    assert final["status"] == 0
    for item in previous:
        assert item["status"] == 1 and item["parent_decision_id"] == final["id"]
