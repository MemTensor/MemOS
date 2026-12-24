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
