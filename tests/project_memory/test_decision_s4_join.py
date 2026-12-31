"""Confirmations preserve evidence and never queue behind a content edit."""

from unittest.mock import Mock

import pytest

from memos.project_memory.add_merge import prepare_merge
from memos.project_memory.store import Scope
from tests.project_memory import test_decision_status as db
from tests.project_memory.test_decision_join import join, member
from tests.project_memory.test_decision_overwrite import overwrite
from tests.project_memory.test_decision_routing import _same_batch_plan
from tests.project_memory.test_decision_s4_targets import fetch, modify, prepare, root_of


setup = db.setup

RULE = "Access: auditors; validity: 1 day"


@pytest.mark.parametrize("kind", ["modify", "overwrite"])
@pytest.mark.parametrize("changed", [False, True])
def test_join_validates_only_exact_content_before_appending(setup, monkeypatch, kind, changed):
    store, _, _, _, space, _ = setup
    seed = prepare(store, member(store, space, "seed", 1, RULE))
    db.commit(store, seed)

    def confirm(old, key):
        return [dict(join(key, old[0]["id"]), confirmed_content="validity: 1 day")]

    later = prepare(store, member(store, space, "bob", 5, "I confirm validity: 1 day"), confirm)
    text = "Access: staff; validity: " + ("10 days" if changed else "1 day")
    race = prepare(
        store, member(store, space, "alice", 3, text), modify if kind == "modify" else overwrite
    )
    db.commit(store, race)
    monkeypatch.setattr(
        "memos.project_memory.entry_hot.reserved", lambda *a: {"decision:" + root_of(race)}
    )
    assert not db.commit(store, later).get("entries_failed")
    rows = fetch(store)
    assert ("bob" in rows[text]["user_ids"]) == (not changed)
    assert ("bob" in rows[RULE]["user_ids"]) == changed
    assert rows[text]["extra"]["item_version"] == (2 if kind == "modify" else 1)
    assert later["draft_entries"]["bob"]["entries"] == [root_of(seed) if changed else root_of(race)]
    if not changed:
        extra = rows[text]["extra"]
        assert extra["sources"][-1]["confirmed_content"] == "validity: 1 day"
        assert extra["confirmation_revision"] == 2
        assert extra["confirmation_revisions"][0]["source_count"] == 1


def test_fixed_join_can_confirm_a_previously_archived_version(setup):
    store, _, _, _, space, _ = setup
    seed = prepare(store, member(store, space, "seed", 1, RULE))
    db.commit(store, seed)
    race = prepare(store, member(store, space, "alice", 3, "No access"), overwrite)
    db.commit(store, race)

    def confirm(old, key):
        (history,) = old[0]["history"]
        assert history["content"] == RULE
        return [dict(join(key, history["id"]), target_mode="fixed")]

    later = prepare(
        store, member(store, space, "bob", 5, "I confirm the earlier rule " + RULE), confirm
    )
    assert not db.commit(store, later).get("entries_failed")
    rows = fetch(store)
    assert rows[RULE]["status"] == 1 and "bob" in rows[RULE]["user_ids"]
    assert rows["No access"]["status"] == 0 and "bob" not in rows["No access"]["user_ids"]


def test_busy_modify_does_not_hold_back_confirmation(setup, monkeypatch):
    store, plan = _same_batch_plan(
        setup, monkeypatch, False, "Change access to staff", "Confirmed " + RULE
    )
    space = plan["space_id"]
    seed = prepare(store, member(store, space, "seed", 1, RULE))
    db.commit(store, seed)
    hub = Mock()
    hub.write.return_value = {
        "actions": [*modify([{"id": "d0"}], "d1"), dict(join("d2", "d0"), target_mode="fixed")],
        "partial_replacements": [],
    }
    changes = prepare_merge(hub, plan, store=store)
    monkeypatch.setattr(
        "memos.project_memory.entry_hot.reserved", lambda *a: {"decision:" + root_of(seed)}
    )
    changes["decision_batch"]["busy_entries"] = {"decision:" + root_of(seed)}
    (failed,) = db.commit(store, changes)["entries_failed"]
    assert failed["draft_ids"] == ["both"] and failed["deferred"]
    assert fetch(store)[RULE]["extra"]["sources"][-1]["type"] == "confirmation"


def test_legacy_revision_requires_a_single_verified_replacement_edge(setup):
    store, _, _, _, space, _ = setup
    first = prepare(store, member(store, space, "first", 1, RULE))
    db.commit(store, first)
    replacement = prepare(store, member(store, space, "replacement", 2, "No access"), overwrite)
    db.commit(store, replacement)
    with store.transaction() as cur:
        # Earlier workers kept status_updated_by and the successor's supersedes
        # array. A settled objection can have the same physical parent.
        cur.execute(
            "UPDATE project_entries SET extra=extra-'successor_id'-'successor_kind' WHERE id=%s",
            (root_of(first),),
        )
        cur.execute(
            """INSERT INTO project_entries(id,space_id,entry_type,status,parent_decision_id,
                    content,chat_time,user_ids,extra)
                    SELECT 'objection',space_id,'decision',1,parent_decision_id,
                    'Settled dispute',chat_time,user_ids,extra FROM project_entries WHERE id=%s""",
            (root_of(first),),
        )

    def confirm(old, key):
        (version,) = old[0]["history"]
        assert version["content"] == RULE
        return [dict(join(key, version["id"]), target_mode="fixed")]

    edit = prepare(
        store, member(store, space, "bob", 3, "I agree with the old rule " + RULE), confirm
    )
    db.commit(store, edit)
    rows = fetch(store)
    assert "bob" in rows[RULE]["user_ids"]
    assert "bob" not in rows["No access"]["user_ids"]
    assert "bob" not in rows["Settled dispute"]["user_ids"]


def test_missing_join_target_requires_replanning_without_new_active(setup):
    store, _, _, _, space, _ = setup
    seed = prepare(store, member(store, space, "seed", 1, RULE))
    db.commit(store, seed)
    content = "I confirm validity: 1 day"
    later = prepare(
        store, member(store, space, "bob", 5, content), lambda old, key: [join(key, old[0]["id"])]
    )
    with store.transaction() as cur:
        cur.execute("DELETE FROM project_entries WHERE id=%s", (root_of(seed),))
    with pytest.raises(db.StaleSnapshot, match="join target"):
        db.commit(store, later)
    assert not fetch(store)


@pytest.mark.parametrize("other_member", [True, False])
@pytest.mark.parametrize("confirmation", ["whole", "clause", "earlier"])
def test_join_retires_only_the_switching_members_earlier_objection(
    setup, other_member, confirmation
):
    store, _, reader, tenant, space, _ = setup
    seed = prepare(store, member(store, space, "seed", 1, RULE))
    db.commit(store, seed)

    def oppose(old, key):
        return [db.change(key, "conflict", old[0]["id"])]

    db.commit(store, prepare(store, db.stage(store, space, "vote", 3, "No access"), oppose))
    if other_member:
        db.commit(store, prepare(store, member(store, space, "bob", 4, "Staff only"), oppose))

    def agree(old, key):
        action = join(key, old[0]["id"])
        if confirmation == "clause":
            action["confirmed_content"] = "validity: 1 day"
        return [action]

    day = 2 if confirmation == "earlier" else 5
    plan = db.stage(store, space, "agree", day, "I agree with " + RULE)
    changes = prepare(store, plan, agree)
    assert not db.commit(store, changes).get("entries_failed")
    rows = fetch(store)
    assert rows[RULE]["status"] == 0 and rows[RULE]["user_ids"] == ["seed", "user"]
    assert rows["No access"]["status"] == (1 if confirmation == "whole" else 2)
    assert rows["No access"]["parent_decision_id"] == root_of(seed)
    if other_member:
        assert rows["Staff only"]["status"] == 2
    result = reader.get(Scope(tenant, (space,)), root_of(seed))
    assert len(result.get("conflicts", [])) == other_member + (confirmation != "whole")
    if confirmation == "whole":
        assert rows["No access"]["extra"]["objection_to"] == root_of(seed)
        assert [item["content"] for item in result["history"]] == ["No access"]


@pytest.mark.parametrize("settle_first", [False, True])
def test_join_objection_keeps_both_members_on_the_vote_through_ruling(setup, settle_first):
    store, _, reader, tenant, space, _ = setup
    seed = prepare(store, member(store, space, "alice", 1, "Limit 60 seconds"))
    db.commit(store, seed)

    def oppose(old, key):
        return [db.change(key, "conflict", old[0]["id"])]

    vote = prepare(store, member(store, space, "bob", 2, "Limit 90 seconds"), oppose)
    db.commit(store, vote)
    parent = fetch(store)["Limit 60 seconds"]

    def support(old, key):
        assert old[1]["status"] == 2
        return [join(key, old[1]["id"])]

    plan = member(store, space, "dan", 3, "I support 90 seconds")
    confirmation = prepare(store, plan, support)

    def settle(old, key):
        return [*overwrite(old, key), db.change(old[1]["id"], "archived", key)]

    def rule():
        ruling = prepare(store, member(store, space, "alice2", 4, "Final 90 seconds"), settle)
        assert not db.commit(store, ruling).get("entries_failed")

    if settle_first:
        rule()
    assert not db.commit(store, confirmation).get("entries_failed")
    assert confirmation["draft_entries"]["dan"]["entries"] == [root_of(vote)]
    hub = Mock()
    replay = prepare_merge(hub, plan, store=store)
    hub.write.assert_not_called()
    assert replay["draft_entries"]["dan"]["entries"] == [root_of(vote)]
    if not settle_first:
        root, child = fetch(store).values()
        assert root["status"] == 0 and root["user_ids"] == ["alice"]
        assert root["update_time"] > parent["update_time"]
        assert child["status"] == 2 and child["parent_decision_id"] == root["id"]
        from memos.project_memory.store import _search_conflicts

        detail = reader.get(Scope(tenant, (space,)), root["id"])
        entry = reader.db.get_entry(root["id"])
        for view in [detail["conflicts"], _search_conflicts(entry.conflicts)]:
            (objection,) = view
            assert [s["user_ids"] for s in objection["sources"]] == [["bob"], ["dan"]]
        rule()
    root, child, final = fetch(store).values()
    assert [root["status"], child["status"], final["status"]] == [1, 1, 0]
    assert child["parent_decision_id"] == final["id"]
    assert child["user_ids"] == ["bob", "dan"]
    assert [s["user_ids"] for s in child["extra"]["sources"]] == [["bob"], ["dan"]]
    assert not reader.get(Scope(tenant, (space,)), final["id"]).get("conflicts")


@pytest.mark.parametrize("leave_first", [False, True])
@pytest.mark.parametrize("switch", ["active", "amend"])
def test_switching_member_leaves_the_other_vote_open(setup, switch, leave_first):
    store, _, reader, tenant, space, _ = setup
    seed = prepare(store, member(store, space, "seed", 1, "Limit 60 seconds"))
    db.commit(store, seed)
    first = db.stage if leave_first else member
    second = member if leave_first else db.stage
    vote = prepare(
        store,
        first(store, space, "bob", 2, "Limit 90 seconds"),
        lambda old, key: [db.change(key, "conflict", old[0]["id"])],
    )
    db.commit(store, vote)
    support = prepare(
        store,
        second(store, space, "dan", 3, "I support 90 seconds"),
        lambda old, key: [join(key, old[1]["id"])],
    )
    db.commit(store, support)

    def update(old, key):
        if switch == "active":
            return [join(key, old[0]["id"])]
        return [db.change(old[1]["id"], "archived", key), db.change(key, "conflict", old[0]["id"])]

    text = "I confirm 60 seconds" if switch == "active" else "I now prefer 75 seconds"
    plan = db.stage(store, space, "switch", 4, text)
    edit = prepare(store, plan, update)
    assert not db.commit(store, edit).get("entries_failed")
    assert not db.commit(store, edit).get("entries_failed")
    result = reader.get(Scope(tenant, (space,)), root_of(seed))
    assert result["content"] == "Limit 60 seconds"
    assert len(result["conflicts"]) == (2 if switch == "amend" else 1)
    kept = next(c for c in result["conflicts"] if c["content"] == "Limit 90 seconds")
    assert kept["user_ids"] == (["dan"] if leave_first else ["bob"])
    assert [s["user_ids"] for s in kept["sources"]] == [kept["user_ids"]]
    assert kept["sources"][0]["message_id"] == ("dan" if leave_first else "bob")
    assert "user" in result["history"][0]["user_ids"]
    if switch == "amend":
        assert result["conflicts"][-1]["user_ids"] == ["user"]
    else:
        assert result["user_ids"] == ["seed", "user"]


def _two_members(setup, monkeypatch, first, second):
    store, plan = _same_batch_plan(setup, monkeypatch, False, first, second)
    space = plan["space_id"]
    episode = plan["assignments"][0]["episodes"][0]
    episode["drafts"][0].update(authors=["dan"], origin_task_id="support")
    episode["drafts"][0]["chat_time"] = db.event("support", 3)["chat_time"]
    episode["drafts"][1]["chat_time"] = db.event("withdraw", 4)["chat_time"]
    from memos.project_memory.add_store import json_value

    with store.transaction() as cur:
        cur.execute("UPDATE messages SET task_id='support' WHERE message_id='both'")
        cur.execute(
            """UPDATE add_jobs SET drafts=%s, task_ids='{support,task}',
            organize_result=jsonb_set(organize_result,'{task_owners,support}',%s)
                || '{"task_ranges":{"support":[1,1],"task":[2,2]}}'::jsonb
            WHERE episode_id='both'""",
            (json_value(episode["drafts"]), json_value({"user_id": "dan"})),
        )
    plan["assignments"][0]["episodes"][0] = store.load_episode("both")
    return store, plan, space


def test_support_and_withdrawal_in_one_commit_leave_new_supporter(setup, monkeypatch):
    store, plan, space = _two_members(
        setup, monkeypatch, "I support 90 seconds", "I confirm 60 seconds"
    )
    seed = prepare(store, member(store, space, "seed", 1, "Limit 60 seconds"))
    db.commit(store, seed)
    vote = prepare(
        store,
        db.stage(store, space, "bob", 2, "Limit 90 seconds"),
        lambda old, key: [db.change(key, "conflict", old[0]["id"])],
    )
    db.commit(store, vote)
    hub = Mock()
    hub.write.return_value = {
        "actions": [join("d2", "d1"), join("d3", "d0")],
        "partial_replacements": [],
    }
    changes = prepare_merge(hub, plan, store=store)
    assert not db.commit(store, changes).get("entries_failed")
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT user_ids FROM project_entries WHERE status=2")
        assert [row["user_ids"] for row in cur.fetchall()] == [["dan"]]


@pytest.mark.parametrize("other", ["none", "third_vote", "coauthor", "late_vote", "outsider"])
def test_only_unanimous_switch_can_make_the_objected_value_current(setup, other):
    store, _, reader, tenant, space, _ = setup
    seed = prepare(store, db.stage(store, space, "alice", 1, "Limit 60 seconds"))
    db.commit(store, seed)

    def oppose(old, key):
        return [{"id": key, "action": "conflict", "target_id": old[0]["id"]}]

    vote = prepare(store, member(store, space, "bob", 2, "Limit 90 seconds"), oppose)
    db.commit(store, vote)
    if other == "coauthor":
        db.commit(
            store,
            prepare(
                store,
                member(store, space, "co", 3, "Keep 60 seconds"),
                lambda old, key: [join(key, old[0]["id"])],
            ),
        )

    def third():
        db.commit(
            store, prepare(store, member(store, space, "carol", 3, "Limit 75 seconds"), oppose)
        )

    if other == "third_vote":
        third()
    switch = member if other == "outsider" else db.stage
    plan = switch(store, space, "switch", 4, "Support 90 seconds")
    changes = prepare(store, plan, lambda old, key: [join(key, old[1]["id"])])
    if other == "late_vote":
        third()
    assert not db.commit(store, changes).get("entries_failed")
    assert not db.commit(store, changes).get("entries_failed")
    rows = fetch(store)
    original = rows["Limit 60 seconds"]
    supported = rows["Limit 90 seconds"]
    assert supported["user_ids"] == ["bob", "switch" if other == "outsider" else "user"]
    if other == "none":
        assert original["status"] == 1 and original["parent_decision_id"] == root_of(vote)
        assert supported["status"] == 0 and supported["parent_decision_id"] is None
        detail = reader.get(Scope(tenant, (space,)), supported["id"])
        assert not detail.get("conflicts")
        assert [s["content"] for s in detail["history"]] == ["Limit 60 seconds"]
    else:
        assert original["status"] == 0 and supported["status"] == 2
        assert supported["parent_decision_id"] == root_of(seed)


@pytest.mark.parametrize("late", ["overwrite", "switch"])
def test_late_action_cannot_reverse_a_later_consensus_or_confirmation(setup, late):
    store, _, _, _, space, _ = setup
    seed = prepare(store, db.stage(store, space, "alice", 1, "Limit 60 seconds"))
    db.commit(store, seed)
    vote = prepare(
        store,
        member(store, space, "bob", 2, "Limit 90 seconds"),
        lambda old, key: [db.change(key, "conflict", old[0]["id"])],
    )
    db.commit(store, vote)

    def support(n):
        return lambda old, key: [join(key, old[n]["id"])]

    target = 1 if late == "overwrite" else 0
    text = "Support 90 seconds" if target else "Keep 60 seconds"
    db.commit(store, prepare(store, db.stage(store, space, "later", 4, text), support(target)))
    if late == "overwrite":
        plan = member(store, space, "earlier", 3, "Limit 75 seconds")
        edit = prepare(store, plan, overwrite)
        assert edit["decision_batch"]["updates"][root_of(edit)]["status"] == 1
    else:
        edit = prepare(
            store, db.stage(store, space, "earlier", 3, "Support 90 seconds"), support(1)
        )
    assert not db.commit(store, edit).get("entries_failed")
    active = [r["id"] for r in fetch(store).values() if r["status"] == 0]
    assert active == [root_of(vote if target else seed)]


def test_switch_between_objections_only_moves_the_member_who_switched(setup):
    store, _, reader, tenant, space, _ = setup
    seed = prepare(store, member(store, space, "alice", 1, "Limit 60 seconds"))
    db.commit(store, seed)

    def oppose(old, key):
        return [db.change(key, "conflict", old[0]["id"])]

    db.commit(store, prepare(store, db.stage(store, space, "bob", 2, "Limit 90 seconds"), oppose))
    db.commit(store, prepare(store, member(store, space, "carol", 3, "Limit 75 seconds"), oppose))
    for who, name, day, value in [(member, "dan", 4, 90), (db.stage, "switch", 5, 75)]:
        plan = who(store, space, name, day, f"Support {value} seconds")
        change = prepare(
            store,
            plan,
            lambda old, key, value=value: [join(key, old[1 if value == 90 else 2]["id"])],
        )
        assert not db.commit(store, change).get("entries_failed")
    result = reader.get(Scope(tenant, (space,)), root_of(seed))
    assert result["content"] == "Limit 60 seconds"
    assert {v["content"]: v["user_ids"] for v in result["conflicts"]} == {
        "Limit 90 seconds": ["dan"],
        "Limit 75 seconds": ["carol", "user"],
    }
    assert [r["user_ids"] for r in result["history"]] == [["user", "dan"]]


def test_last_active_supporter_can_follow_the_first_to_an_objection(setup):
    store, _, _, _, space, _ = setup
    db.commit(store, prepare(store, db.stage(store, space, "alice", 1, "Limit 60 seconds")))

    def switch(old, key):
        return [join(key, old[1]["id"])]

    db.commit(
        store,
        prepare(
            store,
            member(store, space, "dan", 2, "Keep 60 seconds"),
            lambda old, key: [join(key, old[0]["id"])],
        ),
    )
    db.commit(
        store,
        prepare(
            store,
            member(store, space, "bob", 3, "Limit 90 seconds"),
            lambda old, key: [db.change(key, "conflict", old[0]["id"])],
        ),
    )
    db.commit(
        store, prepare(store, db.stage(store, space, "move", 4, "Support 90 seconds"), switch)
    )
    original = fetch(store)["Limit 60 seconds"]
    assert original["status"] == 0 and original["user_ids"] == ["dan"]
    assert original["extra"]["sources"][0]["user_ids"] == ["user"]
    plan = member(store, space, "last", 5, "Support 90 seconds", user="dan")
    db.commit(store, prepare(store, plan, switch))
    rows = fetch(store)
    assert rows["Limit 60 seconds"]["status"] == 1
    assert rows["Limit 90 seconds"]["status"] == 0
    assert rows["Limit 90 seconds"]["user_ids"] == ["bob", "user", "dan"]


@pytest.mark.parametrize("other", ["none", "third", "outsider"])
def test_joining_a_new_objection_matches_separate_commits(setup, monkeypatch, other):
    store, plan, space = _two_members(
        setup, monkeypatch, "Limit 90 seconds", "I support 90 seconds"
    )
    author = member if other == "outsider" else db.stage
    db.commit(store, prepare(store, author(store, space, "seed", 1, "Limit 60 seconds")))
    if other == "third":
        db.commit(
            store,
            prepare(
                store,
                member(store, space, "carol", 2, "Limit 75 seconds"),
                lambda old, key: [db.change(key, "conflict", old[0]["id"])],
            ),
        )
    hub = Mock()
    vote, support = ("d2", "d3") if other == "third" else ("d1", "d2")
    hub.write.return_value = {
        "actions": [{"id": vote, "action": "conflict", "target_id": "d0"}, join(support, vote)]
    }
    changes = prepare_merge(hub, plan, store=store)
    assert not db.commit(store, changes).get("entries_failed")
    rows = fetch(store)
    winner = rows["Limit 90 seconds"]
    assert winner["user_ids"] == ["dan", "user"]
    if other == "none":
        assert rows["Limit 60 seconds"]["parent_decision_id"] == winner["id"]
        assert rows["Limit 60 seconds"]["status"] == 1 and winner["status"] == 0
        assert winner["extra"]["effective_time"] == db.event("support", 4)["chat_time"]
    else:
        assert rows["Limit 60 seconds"]["status"] == 0 and winner["status"] == 2
