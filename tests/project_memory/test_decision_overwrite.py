from unittest.mock import Mock

import pytest

from memos.project_memory.decision_status import judge_batch
from memos.project_memory.entry_groups import refresh_candidates
from tests.project_memory.test_decision_status import (
    active,
    change,
    commit,
    event,
    prepare,
    setup,  # noqa: F401
    stage,
)


def overwrite(old, new):
    return [
        change(old[0]["id"], "archived", new),
        dict(change(new, "active"), write_type="overwrite"),
    ]


@pytest.mark.parametrize("kind", ["create", "overwrite", "modify"])
def test_write_type_contract(kind):
    hub = Mock()
    new = event("b", 2)
    before = event("a", 1)
    action = dict(change("b", "active"), write_type=kind)
    actions = [action]
    if kind != "create":
        actions.append(change("a", "archived", "b"))
    if kind == "modify":
        action.update(updated_content="pool", inherit_from=["a"])
    hub.write.return_value = {"actions": actions}
    assert judge_batch(hub, [before], [new])["b"]["write_type"] == kind
    assert "write_type" in hub.write.call_args.args[1]
    action["write_type"] = "invalid"
    changes = judge_batch(hub, [before], [new])
    assert changes and all("reject" in change for change in changes.values())


def test_overwrite_cannot_replace_without_a_target():
    hub = Mock()
    hub.write.return_value = {"actions": [dict(change("b", "active"), write_type="overwrite")]}
    changes = judge_batch(hub, [], [event("b", 2)])
    assert changes and all("reject" in change for change in changes.values())


@pytest.mark.parametrize("first", ["overwrite", "modify"])
@pytest.mark.parametrize("second", ["overwrite", "modify"])
def test_stale_write_pairs(setup, first, second):  # noqa: F811
    store, _, _, _, space, _ = setup
    commit(store, prepare(store, stage(store, space, "seed", 1, "pool"), active))

    def modify(old, new):
        return [
            change(old[0]["id"], "archived", new),
            dict(
                change(new, "active"),
                write_type="modify",
                updated_content="pool",
                inherit_from=[old[0]["id"]],
            ),
        ]

    writes = {"overwrite": overwrite, "modify": modify}
    a = prepare(store, stage(store, space, "first", 2, "pool"), writes[first])
    b = prepare(store, stage(store, space, "second", 3, "pool"), writes[second])
    refresh_candidates(store, b)
    commit(store, a)
    result = commit(store, b)
    if second == "modify":
        assert result["entries_failed"][0]["reason"] == "version_conflict"
    else:
        assert not result.get("entries_failed")
        with store.transaction() as cur:
            cur.execute(
                "SELECT status FROM project_entries WHERE id=%s",
                (next(iter(b["decision_batch"]["rows"])),),
            )
            assert cur.fetchone()["status"] == 0


def test_stale_overwrites_follow_changed_parent_and_keep_all_history(setup):  # noqa: F811
    store, _, _, _, space, _ = setup
    commit(store, prepare(store, stage(store, space, "seed", 5, "original"), active))
    writes = []
    for name, when in [("later", 12), ("middle", 9), ("earliest", 2), ("equal", 12)]:
        changes = prepare(store, stage(store, space, name, when, name), overwrite)
        refresh_candidates(store, changes)
        writes.append(changes)
    for changes in writes:
        assert not commit(store, changes).get("entries_failed")
    with store.transaction() as cur:
        cur.execute(
            "SELECT id,content,status,parent_decision_id FROM project_entries ORDER BY status,chat_time"
        )
        latest, *history = cur.fetchall()
        assert latest["content"] == "equal"
        assert [row["content"] for row in history] == ["earliest", "original", "middle", "later"]
        assert all(
            row["status"] == 1 and row["parent_decision_id"] == latest["id"] for row in history
        )


def test_queued_overwrite_survives_new_parent_without_rejudging(setup):  # noqa: F811
    from memos.project_memory.add_index import index_changeset
    from memos.project_memory.add_merge import prepare_merge
    from memos.project_memory.entry_groups import apply_groups

    store, _, _, _, space, _ = setup
    commit(store, prepare(store, stage(store, space, "seed", 1, "pool"), active))
    plan = stage(store, space, "waiting", 3, "new")
    batch = prepare(store, plan, overwrite)["decision_batch"]
    (source,) = batch["snapshot"]
    batch["busy_entries"] = {"decision:" + source}
    failures = []
    with store.transaction() as cur:
        assert not apply_groups(cur, space, batch, {}, {}, failures)
    commit(store, prepare(store, stage(store, space, "winner", 2, "other"), overwrite))
    plan["queued_overwrites"] = [failures[0]["overwrite"]]
    hub = Mock()
    changes = prepare_merge(hub, plan, store=store)
    hub.write.assert_not_called()
    hub.judge.assert_not_called()
    changes = index_changeset(changes, lambda texts: [[0.1, 0.2, 0.3] for _ in texts], 3)
    refresh_candidates(store, changes)
    assert not commit(store, changes).get("entries_failed")
    with store.transaction() as cur:
        cur.execute("SELECT content,status FROM project_entries ORDER BY chat_time")
        assert [(r["content"], r["status"]) for r in cur.fetchall()] == [
            ("pool", 1),
            ("other", 1),
            ("new", 0),
        ]


@pytest.mark.parametrize("older", [True, False])
def test_create_with_explicit_retirement_is_one_overwrite(older):
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            dict(change("new", "active"), write_type="create"),
            change("prior", "archived", "new"),
            dict(change("independent", "active"), write_type="create"),
        ]
    }
    incoming = [event("new", 1 if older else 3), event("independent", 4)]
    result = judge_batch(hub, [event("prior", 2)], incoming)
    hub.write.assert_called_once()
    assert result["independent"]["write_type"] == "create"
    assert result["new"]["write_type"] == "overwrite"
    if older:
        assert "prior" not in result
        assert (result["new"]["status"], result["new"]["target_id"]) == (1, "prior")
    else:
        assert result["new"]["status"] == 0
        assert (result["prior"]["status"], result["prior"]["target_id"]) == (1, "new")


@pytest.mark.parametrize("redirect", [True, False])
def test_replacement_does_not_require_or_migrate_objections(redirect):
    hub = Mock()
    old = [event("root", 1), dict(event("objection", 2, 2), parent_decision_id="root")]
    actions = overwrite(old, "new")
    if redirect:
        actions.append(change("objection", "conflict", "new"))
    hub.write.return_value = {"actions": actions}
    result = judge_batch(hub, old, [event("new", 3)])
    hub.write.assert_called_once()
    assert set(result) == {"root", "new"}
    assert result["root"]["target_id"] == "new" and result["new"]["status"] == 0


def test_displaced_objection_is_not_carried_to_the_next_window():
    from memos.project_memory.entry_checkpoint import checkpoints

    old = [event("root", 1), dict(event("objection", 2, 2), parent_decision_id="root")]
    batch = [event(f"d{i}", 3) for i in range(13)]
    hub = Mock()
    hub.write.side_effect = [
        {"actions": [*overwrite(old, "d0"), *(change(f"d{i}", "active") for i in range(1, 12))]},
        {"actions": [change("d12", "active")]},
    ]
    with checkpoints({}, lambda _: None):
        judge_batch(hub, old, batch)
    later = hub.write.call_args.args[2]["existing_decisions"]
    assert {row["id"] for row in later} == {f"d{i}" for i in range(12)}
