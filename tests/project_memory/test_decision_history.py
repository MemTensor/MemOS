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
            "SELECT id,content,status,parent_decision_id,chat_time,extra FROM project_entries "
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


def replace(old, new):
    return [
        change(old[0]["id"], "archived", new),
        dict(change(new, "active"), write_type="overwrite"),
    ]


@pytest.mark.parametrize("kind", ["join", "pending_join", "conflict", "overwrite"])
def test_earlier_window_keeps_its_logical_target_when_a_later_window_replaces_it(
    setup, monkeypatch, kind
):
    from unittest.mock import Mock

    from memos.project_memory import entry_checkpoint
    from memos.project_memory.decision_status import apply_status, plan_status

    store, _, _, _, space, _ = setup
    if kind != "pending_join":
        write(store, space, "A", 1, active)
    episodes = [
        stage(store, space, text, i, text)["staging_episode"]
        for i, text in enumerate("AXD" if kind == "pending_join" else "XD", 2)
    ]
    monkeypatch.setattr(entry_checkpoint, "windows", lambda rows: [[r] for r in rows])

    def answer(scope, prompt, inputs):
        (new,) = inputs["new_decisions"]
        if new["content"] == "A":
            return {"actions": active([], new["id"])}
        parent = next(row for row in inputs["existing_decisions"] if row["status"] == 0)
        if new["content"] == "X" and kind != "overwrite":
            return {
                "actions": [
                    change(new["id"], "join" if kind == "pending_join" else kind, parent["id"])
                ]
            }
        return {"actions": replace([parent], new["id"])}

    hub = Mock()
    hub.write.side_effect = answer
    with entry_checkpoint.checkpoints({}, lambda _: None):
        batch = plan_status(store, hub, space, [{"topicless": True, "episodes": episodes}])
    with store.transaction() as cur:
        apply_status(cur, space, batch, {}, {ep["id"]: ep for ep in episodes})
        cur.execute(
            "SELECT id,content,status,parent_decision_id,chat_time,extra FROM project_entries WHERE space_id=%s",
            (space,),
        )
        items = {r["content"]: r for r in cur.fetchall()}
    assert items["D"]["status"] == 0 and items["A"]["parent_decision_id"] == items["D"]["id"]
    if kind in ("join", "pending_join"):
        assert len(items["A"]["extra"]["sources"]) == 2 and len(items) == 2
    elif kind == "conflict":
        assert items["X"]["status"] == 2 and items["X"]["parent_decision_id"] == items["A"]["id"]
    else:
        assert items["D"]["extra"]["supersedes"] == [items["X"]["id"]]
        assert items["A"]["extra"]["successor_id"] == items["X"]["id"]
        assert items["X"]["extra"]["successor_id"] == items["D"]["id"]
        assert items["X"]["extra"]["supersedes"] == [items["A"]["id"]]
        assert items["X"]["parent_decision_id"] == items["D"]["id"]


def seed(store, space):
    write(store, space, "C", 1, active)
    write(store, space, "B", 3, replace)
    return write(store, space, "A", 5, replace)


def test_historical_conflict_remains_reachable_after_another_replacement(setup):
    store, _, _, _, space, project = setup
    seed(store, space)

    def dispute(old, new):
        (root,) = old
        (version,) = root["history"]
        assert version["content"] == "C"
        return [change(new, "conflict", version["id"])]

    quote = "I object to the January 1 rule"
    write(store, space, quote, 6, dispute)
    items = write(store, space, "D", 7, replace)
    assert items[quote]["parent_decision_id"] == items["C"]["id"]
    assert items["D"]["extra"]["supersedes"] == [items["A"]["id"]]
    assert items["D"]["status"] == 0
    assert all(items[k]["parent_decision_id"] == items["D"]["id"] for k in "ABC")
    assert items[quote]["status"] == 2
    root = project.get_entry(items[quote]["id"])
    assert root.id == items["D"]["id"] and not root.conflicts
    assert root.history[0].conflicts[0].source.quote == quote


@pytest.mark.parametrize(("draft", "day"), [("d2", 3), ("d1", 1)])
def test_historical_conflict_rejects_foreign_or_newer_references(draft, day):
    from unittest.mock import Mock

    from memos.project_memory.decision_status import judge_batch
    from tests.project_memory.test_decision_status import event

    hub = Mock()
    current = event("d0", 4)
    current["history"] = [dict(event("d0.h1", 2, 1), referenced_by=["d1"], parent_decision_id="d0")]
    new = [event("d1", day), event("d2", 3)]
    actions = [change(draft, "conflict", "d0.h1")]
    sibling = "d1" if draft == "d2" else "d2"
    actions += active([], sibling)
    hub.write.return_value = {"actions": actions}
    result = judge_batch(hub, [current], new, isolate_actions=True)
    assert "reject" in result[draft] and result[sibling]["status"] == 0


def test_closed_objection_with_a_legacy_edge_is_not_a_rule_alias(setup):
    from memos.project_memory.decision_history import referenced_history

    store, _, _, _, space, _ = setup
    items = seed(store, space)
    with store.transaction() as cur:
        cur.execute(
            "UPDATE project_entries SET extra=extra||jsonb_build_object('objection_to', parent_decision_id) WHERE id=%s",
            (items["C"]["id"],),
        )
        rows = referenced_history(
            cur,
            space,
            [{"id": items["A"]["id"], "status": 0}],
            {"incoming": {"source_message": "I object to the January 1 rule"}},
        )
    assert not rows


def assert_edges(items, order, project):
    from itertools import pairwise

    current = project.get_entry(items[order[0]]["id"])
    edges = {r.id: r.supersedes for r in current.history}
    edges[current.id] = current.extra.supersedes
    for a, b in pairwise(order):
        after, before = items[a], items[b]
        assert after["extra"]["supersedes"] == [before["id"]]
        assert before["extra"]["successor_id"] == after["id"]
        assert edges[after["id"]] == [before["id"]]
        assert before["parent_decision_id"] == current.id and before["status"] == 1
    assert not items[order[-1]]["extra"].get("supersedes")
    assert all(row["extra"]["sources"][0]["quote"] == k for k, row in items.items())


@pytest.mark.parametrize(("day", "order"), [(2, "ABDC"), (4, "ADBC"), (6, "DABC")])
def test_backdated_overwrite_is_inserted_instead_of_orphaned(setup, day, order):
    from memos.project_memory.decision_targets import resolve_target

    store, _, _, _, space, project = setup
    seed(store, space)
    items = write(store, space, "D", day, replace)
    assert_edges(items, order, project)
    with store.transaction(readonly=True) as cur:
        assert (
            resolve_target(cur, space, items["C"]["id"], {"chat_time": items["D"]["chat_time"]})
            == items["D"]["id"]
        )


@pytest.mark.parametrize("kind", ["modify", "overwrite"])
@pytest.mark.parametrize("day", [2, 4, 6])
def test_fixed_correction_stays_adjacent_to_the_cited_revision(setup, kind, day):
    store, _, _, _, space, project = setup
    seed(store, space)

    def amend(old, new):
        (root,) = old
        (version,) = root["history"]
        return [
            change(version["id"], "archived", new),
            dict(change(new, "active"), write_type=kind, target_mode="fixed"),
        ]

    draft = "Correct the January 1 rule"
    items = write(store, space, draft, day, amend)
    assert_edges(items, ["A", "B", draft, "C"], project)
    assert items[draft]["extra"]["historical_target"] == items["C"]["id"]
    assert items[draft]["extra"]["item_version"] == (2 if kind == "modify" else 1)
    assert items["A"]["extra"]["item_version"] == items["B"]["extra"]["item_version"] == 1
