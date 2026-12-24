"""Real PostgreSQL read-back of Decision amendments and objection ownership."""

from __future__ import annotations

from itertools import pairwise

import pytest

from tests.project_memory.test_decision_status import active, change, commit, db, prepare, stage


setup = db.setup


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "0")


def write(store, space, text, day, answer):
    plan = stage(store, space, text, day, text)
    commit(store, prepare(store, plan, answer))
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT id,content,status,parent_decision_id,extra FROM project_entries "
            "WHERE space_id=%s AND entry_type='decision'",
            (space,),
        )
        return {r["content"]: r for r in cur.fetchall()}


def test_amended_objection_points_back_to_its_predecessor(setup):
    store, _, _, _, space, _ = setup
    write(store, space, "rule", 1, active)
    write(store, space, "first", 2, lambda old, new: [change(new, "conflict", old[0]["id"])])

    def amend(old, new):
        rule, first = old
        return [change(first["id"], "archived", new), change(new, "conflict", rule["id"])]

    items = write(store, space, "second", 3, amend)
    assert items["rule"]["status"] == 0
    assert items["first"]["status"] == 1
    assert items["second"]["status"] == 2
    assert (
        items["first"]["parent_decision_id"]
        == items["second"]["parent_decision_id"]
        == items["rule"]["id"]
    )
    assert items["second"]["extra"]["supersedes"] == [items["first"]["id"]]
    assert items["first"]["extra"]["objection_to"] == items["rule"]["id"]
    assert items["first"]["extra"]["status_updated_by"] == items["second"]["id"]


def replace(old, new):
    return [
        change(old[0]["id"], "archived", new),
        dict(change(new, "active"), write_type="overwrite"),
    ]


def seed(store, space):
    write(store, space, "C", 1, active)
    write(store, space, "B", 3, replace)
    return write(store, space, "A", 5, replace)


@pytest.mark.parametrize(("day", "expected"), [(2, "ABDC"), (4, "ADBC"), (6, "ADBC")])
def test_historical_amendment_splices_by_chat_time_below_the_active_root(setup, day, expected):
    store, _, _, _, space, _ = setup
    seed(store, space)

    def amend(old, new):
        (root,) = old
        version = next(v for v in root["historical_versions"] if v["content"] == "C")
        return [change(new, "historical", version["id"])]

    items = write(store, space, "D", day, amend)
    assert items["A"]["status"] == 0
    assert items["D"]["extra"]["historical_target"] == items["C"]["id"]
    for a, b in pairwise(expected):
        assert items[a]["extra"]["supersedes"] == [items[b]["id"]]
        assert items[b]["parent_decision_id"] == items["A"]["id"]
        assert items[b]["status"] == 1
    assert not items["C"]["extra"].get("supersedes")
    current = setup[-1].get_entry(items["A"]["id"])
    edges = {r.id: r.supersedes for r in current.history}
    edges[current.id] = current.extra.supersedes
    assert all(edges[items[a]["id"]] == [items[b]["id"]] for a, b in pairwise(expected))
    assert all(row["extra"]["sources"][0]["quote"] == k for k, row in items.items())


def test_historical_conflict_and_later_replacement_remain_reachable(setup):
    store, _, retrieval, _, space, _ = setup
    seed(store, space)

    def dispute(old, new):
        (root,) = old
        version = next(v for v in root["historical_versions"] if v["content"] == "C")
        return [change(new, "conflict", version["id"])]

    write(store, space, "X", 6, dispute)
    items = write(store, space, "D", 7, replace)
    assert items["X"]["parent_decision_id"] == items["C"]["id"]
    assert items["D"]["extra"]["supersedes"] == [items["A"]["id"]]
    assert items["D"]["status"] == 0
    assert all(items[k]["parent_decision_id"] == items["D"]["id"] for k in "ABC")
    assert items["X"]["status"] == 2


def test_backdated_overwrite_is_inserted_instead_of_orphaned(setup):
    store, _, _, _, space, _ = setup
    seed(store, space)
    items = write(store, space, "D", 2, replace)
    assert items["B"]["extra"]["supersedes"] == [items["D"]["id"]]
    assert items["D"]["extra"]["supersedes"] == [items["C"]["id"]]


@pytest.mark.parametrize("relation", ["resolve", "replace"])
def test_replacing_a_rule_does_not_by_itself_settle_a_dispute(relation):
    from unittest.mock import Mock

    from memos.project_memory.decision_status import judge_batch
    from tests.project_memory.test_decision_status import event

    hub = Mock()
    current = event("d0", 1)
    objection = dict(event("d1", 2, 2), parent_decision_id="d0")
    hub.write.return_value = {
        "selection": {"d2": "matched", "d2:d0": f"{relation}:d0.c1"},
        "actions": [
            change("d0", "archived", "d2"),
            change("d1", "archived", "d2"),
            dict(change("d2", "active"), write_type="overwrite"),
        ],
    }
    changes = judge_batch(
        hub,
        [current, objection],
        [event("d2", 3)],
        history_matches={"d2": [{"id": "d0", "pending": True}]},
    )
    assert changes["d2"]["status"] == 0 and changes["d0"]["target_id"] == "d2"
    assert ("d1" in changes) == (relation == "resolve")


@pytest.mark.parametrize("kind", ["join", "conflict", "overwrite"])
def test_earlier_window_keeps_its_logical_target_when_a_later_window_replaces_it(
    setup, monkeypatch, kind
):
    from unittest.mock import Mock

    from memos.project_memory import entry_checkpoint
    from memos.project_memory.decision_status import apply_status, plan_status

    store, _, _, _, space, _ = setup
    write(store, space, "A", 1, active)
    episodes = [
        stage(store, space, text, i, text)["staging_episode"] for i, text in enumerate("XD", 2)
    ]
    monkeypatch.setattr(entry_checkpoint, "windows", lambda rows: [[r] for r in rows])

    def answer(scope, prompt, inputs):
        parent = next(row for row in inputs["existing_decisions"] if row["status"] == 0)
        (new,) = inputs["new_decisions"]
        if new["content"] == "X" and kind != "overwrite":
            return {"actions": [change(new["id"], kind, parent["id"])]}
        return {"actions": replace([parent], new["id"])}

    hub = Mock()
    hub.write.side_effect = answer
    with entry_checkpoint.checkpoints({}, lambda _: None):
        batch = plan_status(store, hub, space, [{"topicless": True, "episodes": episodes}])
    with store.transaction() as cur:
        apply_status(cur, space, batch, {}, {ep["id"]: ep for ep in episodes})
        cur.execute(
            "SELECT id,content,status,parent_decision_id,extra FROM project_entries WHERE space_id=%s",
            (space,),
        )
        items = {r["content"]: r for r in cur.fetchall()}
    assert items["D"]["status"] == 0 and items["A"]["parent_decision_id"] == items["D"]["id"]
    if kind == "join":
        assert len(items["A"]["extra"]["sources"]) == 2 and len(items) == 2
    elif kind == "conflict":
        assert items["X"]["status"] == 2 and items["X"]["parent_decision_id"] == items["A"]["id"]
    else:
        assert items["D"]["extra"]["supersedes"] == [items["X"]["id"]]
        assert items["X"]["extra"]["supersedes"] == [items["A"]["id"]]
        assert items["X"]["parent_decision_id"] == items["D"]["id"]
