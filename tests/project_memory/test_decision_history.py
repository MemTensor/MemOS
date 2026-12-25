"""Real PostgreSQL read-back of Decision amendments and objection ownership."""

from __future__ import annotations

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


@pytest.mark.parametrize(
    ("author", "day", "parent"), [("Bob", 3, "rule"), ("Alice", 1, "rule"), ("Alice", 3, "other")]
)
def test_amendment_cannot_replace_another_members_or_another_rules_objection(author, day, parent):
    from unittest.mock import Mock

    from memos.project_memory.decision_status import judge_batch
    from memos.project_memory.judge import ModelError
    from tests.project_memory.test_decision_status import event

    hub = Mock()
    old = [
        event("rule", 1),
        dict(event("first", 2, 2), parent_decision_id="rule"),
        event("other", 1),
    ]
    hub.write.return_value = {
        "actions": [change("first", "archived", "second"), change("second", "conflict", parent)]
    }
    with pytest.raises(ModelError, match="objection amendment"):
        judge_batch(hub, old, [dict(event("second", day), user_ids=[author])])
