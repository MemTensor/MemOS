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
    assert rows["appeal"]["parent_decision_id"] == root_of(replacement)
    assert rows["seed"]["parent_decision_id"] == root_of(replacement)
