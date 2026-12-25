"""Topic-scoped Decisions and splitting a shared rule under a write lock."""

from unittest.mock import Mock

import pytest

from memos.project_memory.add_merge import prepare_merge
from tests.project_memory import test_decision_status as db
from tests.project_memory.test_decision_overwrite import overwrite
from tests.project_memory.test_decision_s4_targets import modify, prepare, root_of


setup = db.setup


def shared_seed(store, space):
    seed = prepare(store, db.stage(store, space, "seed", 1, "Write documentation"))
    db.commit(store, seed)
    with store.transaction() as cur:
        for topic, name in [
            ("dev", "API development"),
            ("contracts", "Contract negotiation"),
            ("legal", "Court filing"),
        ]:
            cur.execute(
                "INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,first_chat_time,last_chat_time) VALUES (%s,%s,%s,%s,'',now(),now())",
                (topic, space, name, name + " guidelines"),
            )
        cur.execute(
            "UPDATE project_entries SET topic_ids=ARRAY['dev','contracts','legal'] WHERE id=%s",
            (root_of(seed),),
        )
    return root_of(seed)


@pytest.mark.parametrize("kind", ["overwrite", "modify"])
def test_staged_topic_selection_splits_only_the_requested_scope(setup, monkeypatch, kind):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    store, _, _, _, space, _ = setup
    seed = shared_seed(store, space)
    plan = db.stage(store, space, "dev", 2, "Write API docs")
    plan["staging_episode"]["episode_summary"] = "Develop the SDK"
    hub = Mock()

    def answer(scope, prompt, inputs):
        (old,) = inputs["existing_decisions"]
        (new,) = inputs["new_decisions"]
        assert [c["title"] for c in old["topics"]] == [
            "API development",
            "Contract negotiation",
            "Court filing",
        ]
        assert old["topics"][1]["summary"] == "Contract negotiation guidelines"
        assert (
            new["episode_summary"] == "Develop the SDK"
            and new["source_message"] == "Write API docs"
        )
        assert "target_topic_ids" in prompt
        retirement, decision = (modify if kind == "modify" else overwrite)([old], new["id"])
        decision["target_topic_ids"] = ["dev"]
        return {"actions": [retirement, decision], "partial_replacements": []}

    hub.write.side_effect = answer
    changes = prepare_merge(hub, plan, store=store)
    successor = root_of(changes)
    assert not db.commit(store, changes).get("entries_failed")
    with store.transaction() as cur:
        cur.execute("SELECT * FROM project_entries WHERE entry_type='decision'")
        rows = {r["id"]: r for r in cur.fetchall()}
    assert rows[seed]["status"] == 0 and rows[seed]["topic_ids"] == ["contracts", "legal"]
    assert rows[seed]["extra"]["item_version"] == 1
    assert rows[successor]["status"] == 0 and rows[successor]["topic_ids"] == ["dev"]
    (history,) = [r for r in rows.values() if r["status"] == 1]
    assert history["content"] == "Write documentation" and history["topic_ids"] == ["dev"]
    assert history["parent_decision_id"] == successor
    assert history["extra"]["sources"] == rows[seed]["extra"]["sources"]


def test_rejects_topic_outside_candidate_scope(setup):
    store, _, _, _, space, _ = setup
    seed = shared_seed(store, space)
    plan = db.stage(store, space, "new", 2, "Write API docs")
    hub = Mock()
    retirement, decision = modify([{"id": "d0"}], "d1")
    decision["target_topic_ids"] = ["another_space"]
    hub.write.return_value = {"actions": [retirement, decision], "partial_replacements": []}
    changes = prepare_merge(hub, plan, store=store)
    assert hub.write.call_count == 2
    assert changes["draft_entries"]["new"]["entries"] == []
    db.commit(store, changes)
    with store.transaction() as cur:
        cur.execute("SELECT status,topic_ids FROM project_entries WHERE id=%s", (seed,))
        row = cur.fetchone()
        assert row["status"] == 0 and len(row["topic_ids"]) == 3


def test_only_same_topic_follows_the_new_branch(setup):
    from memos.project_memory.decision_targets import resolve_target

    store, _, _, _, space, _ = setup
    seed = shared_seed(store, space)

    def edit(old, key):
        retirement, decision = modify(old, key)
        return [retirement, dict(decision, target_topic_ids=["dev"])]

    waiting = prepare(store, db.stage(store, space, "second", 3, "Write API docs again"), edit)
    winner = prepare(store, db.stage(store, space, "first", 2, "Write API docs"), edit)
    db.commit(store, winner)
    with store.transaction(readonly=True) as cur:
        assert resolve_target(cur, space, seed, {"topic_ids": ["contracts"]}) == seed
        assert resolve_target(cur, space, seed, {"topic_ids": ["dev"]}) == root_of(winner)
    (failure,) = db.commit(store, waiting)["entries_failed"]
    assert failure["roots"] == [root_of(winner)] and not failure.get("deferred")
    assert failure["actual_version"] == 2
    assert failure["topic_ids"] == ["dev"]


@pytest.mark.parametrize("racer", [overwrite, modify])
def test_stale_overwrite_targets_new_topic_branch_only(setup, racer):
    store, _, _, _, space, _ = setup
    seed = shared_seed(store, space)

    def scoped(kind):
        def reply(old, key):
            retirement, decision = kind(old, key)
            return [retirement, dict(decision, target_topic_ids=["dev"])]

        return reply

    later = prepare(
        store, db.stage(store, space, "later", 3, "Staff write API docs"), scoped(overwrite)
    )
    earlier = prepare(store, db.stage(store, space, "earlier", 2, "API doc updates"), scoped(racer))
    db.commit(store, earlier)
    assert not db.commit(store, later).get("entries_failed")
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE entry_type='decision'")
        rows = {r["id"]: r for r in cur.fetchall()}
    assert rows[seed]["status"] == 0 and rows[seed]["topic_ids"] == ["contracts", "legal"]
    assert rows[root_of(earlier)]["parent_decision_id"] == root_of(later)
    assert rows[root_of(later)]["status"] == 0 and rows[root_of(later)]["topic_ids"] == ["dev"]
