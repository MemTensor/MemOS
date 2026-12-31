"""Confirmations add evidence to a Decision without creating a second active entry."""

from unittest.mock import Mock

import pytest

from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import prepare_merge
from memos.project_memory.add_store import json_value
from memos.project_memory.decision_status import judge_batch
from memos.project_memory.judge import Answer, ModelError
from memos.project_memory.store import Scope
from tests.project_memory import test_decision_status as db
from tests.project_memory.test_decision_routing import _same_batch_plan


setup = db.setup
RULE = "Production callback timeout is 60 seconds."


def join(source, target):
    return {"id": source, "action": "join", "target_id": target}


def embed(texts):
    return [[1.0, 0.0, 0.0] for _ in texts]


def member(store, space, name, day, text, *, user=None):
    user = user or name
    plan = db.stage(store, space, name, day, text)
    draft = plan["staging_episode"]["drafts"][0]
    draft["authors"] = [user]
    with store.transaction() as cur:
        cur.execute(
            """UPDATE add_jobs SET drafts=%s, user_id=%s,
            organize_result=jsonb_set(organize_result,'{task_owners,task,user_id}',%s)
            WHERE episode_id=%s""",
            (json_value([draft]), user, json_value(user), name),
        )
    plan["staging_episode"] = store.load_episode(name)
    return plan


@pytest.mark.parametrize("mode", [None, "legacy"])
@pytest.mark.parametrize("select", [True, False])
@pytest.mark.parametrize("seed_day", [1, 3], ids=["in_order", "out_of_order"])
def test_confirmations_preserve_one_id_across_sessions_retries_and_replacement(
    setup, monkeypatch, select, mode, seed_day
):
    if mode is None:
        monkeypatch.delenv("PROJECT_MEMORY_DECISION_MODE", raising=False)
    else:
        monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", mode)
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", str(select))
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "8" if select else "0")
    store, _, reader, tenant, space, _ = setup
    scope = Scope(tenant, (space,))
    seed = db.prepare(store, member(store, space, "alice", seed_day, RULE), db.active)
    db.commit(store, seed)
    root = seed["draft_entries"]["alice"]["entries"][0]
    hub = Mock()
    hub.judge.return_value = {"d1": Answer("", "matched"), "d1:d0": Answer("", "join:d0.c1")}
    hub.write.return_value = {"actions": [join("d1", "d0")]}

    def prepare(plan):
        return index_changeset(prepare_merge(hub, plan, store=store, embedder=embed), embed, 3)

    b = member(store, space, "bob", 2, "I agree with the 60 second production callback timeout.")
    c = member(store, space, "carol", 2, "Confirmed. " + RULE)
    first = prepare(b)
    assert first["draft_entries"]["bob"]["entries"] == [root]
    hub.write.assert_called_once()
    assert hub.judge.call_count == int(select)
    if select:
        assert (
            hub.write.call_args.args[2]["history_matches"]["d1"][0]["relation"] == "possible_join"
        )
    stale = prepare(c)
    db.commit(store, first)
    assert not db.commit(store, stale).get("entries_failed")
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE space_id=%s", (space,))
        (row,) = cur.fetchall()
    assert row["id"] == root and row["content"] == RULE and row["status"] == 0
    assert row["chat_time"].day == seed_day
    assert row["user_ids"] == ["alice", "bob", "carol"]
    sources = row["extra"]["sources"]
    assert [s["conversation_id"] for s in sources] == ["alice", "bob", "carol"]
    assert [s["type"] for s in sources] == ["primary", "confirmation", "confirmation"]
    assert sources[1]["quote"] == b["staging_episode"]["drafts"][0]["quote"]
    assert sources[1]["chat_time"] == db.event("bob", 2)["chat_time"]
    assert [s["conversation_id"] for s in reader.get(scope, root)["sources"]] == [
        "alice",
        "bob",
        "carol",
    ]
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    newer = member(store, space, "dana", 4, "Production callback timeout changed to 90 seconds.")
    db.commit(
        store,
        db.prepare(
            store,
            newer,
            lambda old, new: [db.change(old[0]["id"], "archived", new), db.change(new, "active")],
        ),
    )
    hub.reset_mock()
    replay = prepare(b)
    assert replay["draft_entries"]["bob"]["entries"] == [root]
    hub.write.assert_not_called()
    hub.judge.assert_not_called()
    history = reader.get(scope, root)["history"]
    assert [s["conversation_id"] for s in history[0]["sources"]] == ["alice", "bob", "carol"]
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT status, user_ids FROM project_entries WHERE space_id=%s ORDER BY status",
            (space,),
        )
        assert [(r["status"], r["user_ids"]) for r in cur.fetchall()] == [
            (0, ["dana"]),
            (1, ["alice", "bob", "carol"]),
        ]


def test_same_batch_confirmation_is_not_inserted_or_embedded_twice(setup, monkeypatch):
    store, plan = _same_batch_plan(setup, monkeypatch, True, RULE, "Confirmed. " + RULE)
    hub = Mock()
    hub.write.return_value = {
        "actions": [dict(db.change("d0", "active"), write_type="create"), join("d1", "d0")]
    }
    from memos.project_memory.entry_checkpoint import checkpoints
    from memos.project_memory.entry_groups import refresh_candidates

    with checkpoints({}, lambda _: None):
        changes = index_changeset(prepare_merge(hub, plan, store=store), embed, 3)
    refresh_candidates(store, changes)
    hub.judge.assert_not_called()
    hub.write.assert_called_once()
    assert len({v["entries"][0] for v in changes["draft_entries"].values()}) == 1
    joined = next(iter(changes["decision_batch"]["joins"]))
    assert "embedding" not in changes["decision_batch"]["rows"][joined]
    db.commit(store, changes)
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE entry_type='decision'")
        (row,) = cur.fetchall()
    assert row["user_ids"] == ["user"]
    assert [s["message_id"] for s in row["extra"]["sources"]] == ["both", "later"]


@pytest.mark.parametrize(
    "actions",
    [
        [db.change("n", "active"), join("n", "a")],
        [join("n", "n")],
        [join("n", "missing")],
        [join("n", "a"), join("n", "a")],
        [db.change("a", "archived", "n"), join("n", "a")],
        [db.change("n", "active"), join("a", "n")],
        [join("n", "unselected")],
    ],
)
def test_reject_invalid_joins(actions):
    hub = Mock()
    hub.write.return_value = {"actions": actions}
    old = [
        db.event("a", 1),
        db.event("unselected", 1),
        dict(db.event("c", 1, 2), parent_decision_id="a"),
    ]
    with pytest.raises(ModelError):
        judge_batch(hub, old, [db.event("n", 2)], history_matches={"n": [{"id": "a"}]})


def test_join_cannot_target_a_join_or_a_later_version():
    hub = Mock()
    hub.write.return_value = {
        "actions": [db.change("first", "active"), join("second", "first"), join("third", "second")],
    }
    with pytest.raises(ModelError, match="final active"):
        judge_batch(hub, [], [db.event("first", 1), db.event("second", 2), db.event("third", 3)])
    hub.write.return_value = {"actions": [join("early", "later")]}
    root = dict(db.event("later", 1), effective_time=db.event("split", 3)["chat_time"])
    with pytest.raises(ModelError, match="earlier or concurrent"):
        judge_batch(hub, [root], [db.event("early", 2)])
    hub.write.return_value = {"actions": [db.change("later", "active"), join("early", "later")]}
    with pytest.raises(ModelError, match="earlier or concurrent"):
        judge_batch(hub, [], [db.event("early", 1), db.event("later", 2)])


def test_out_of_order_confirmation_cannot_retire_a_newer_decision():
    hub = Mock()
    hub.write.return_value = {
        "actions": [db.change("later", "archived", "early"), db.change("early", "active")]
    }
    with pytest.raises(ModelError, match="older event cannot retire"):
        judge_batch(hub, [db.event("later", 2)], [db.event("early", 1)])


def test_multiple_confirmations_and_a_different_scope_in_one_status_call():
    hub = Mock()
    hub.write.return_value = {
        "actions": [db.change("test", "active"), join("b", "a"), join("c", "a")],
        "partial_replacements": [],
    }
    confirm = dict(db.event("b", 2), content=RULE)
    other = dict(db.event("test", 2), content="Staging callback timeout is 60 seconds.")
    result = judge_batch(
        hub,
        [dict(db.event("a", 1), content=RULE)],
        [confirm, dict(confirm, id="c"), other],
        history_matches={"b": [{"id": "a"}], "c": [{"id": "a"}]},
        retained={},
    )
    assert result["b"] == result["c"] == {"join": "a"}
    assert result["test"]["status"] == 0
    hub.write.assert_called_once()
    hub.judge.assert_not_called()


@pytest.mark.parametrize("reverse", [False, True])
def test_duplicate_action_feedback_allows_one_corrected_confirmation(reverse):
    hub = Mock()
    active = {"id": "d1", "action": "active", "target_id": None}
    confirm = join("d1", "d0")
    actions = [active, confirm] if not reverse else [confirm, active]
    hub.write.side_effect = [
        {"actions": actions, "partial_replacements": []},
        {"actions": [confirm], "partial_replacements": []},
    ]
    old = dict(db.event("d0", 1), content=RULE)
    new = dict(db.event("d1", 2), content=RULE)
    result = judge_batch(hub, [old], [new], history_matches={"d1": [{"id": "d0"}]}, retained={})
    assert result == {"d1": {"join": "d0"}}
    assert hub.write.call_count == 2
    retry = hub.write.call_args.args[2]
    assert all(word in retry["validation_error"] for word in ("d1", "active", "join"))
    assert retry["previous_actions"] == actions
    assert "previous_actions" not in hub.write.call_args_list[0].args[2]


def test_reject_ambiguous_legacy_and_mixed_responses():
    hub = Mock()
    confirm = join("d1", "d0")
    legacy = {
        "updates": [{"id": "d1", "status": 0, "target_id": None}],
        "joins": [{"id": "d1", "target_id": "d0"}],
    }
    for bad in (
        legacy,
        {**legacy, "actions": [confirm]},
        {"actions": [dict(confirm, scope_from="d0")]},
        {"actions": [dict(confirm, status=0)]},
        {"actions": [dict(confirm, action="other")]},
    ):
        hub.reset_mock()
        hub.write.return_value = bad
        with pytest.raises(ModelError):
            judge_batch(hub, [db.event("d0", 1)], [db.event("d1", 2)])
        assert hub.write.call_count == 2


def test_concurrent_join_appends_both_confirmations(setup, monkeypatch):
    from memos.project_memory.entry_groups import refresh_candidates

    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "0")
    store, _, _, _, space, _ = setup
    seed = db.prepare(store, member(store, space, "root", 1, RULE), db.active)
    db.commit(store, seed)
    target = seed["draft_entries"]["root"]["entries"]
    hub = Mock()
    hub.write.return_value = {"actions": [join("d1", "d0")]}

    def prepare(user):
        plan = member(store, space, user, 2, "Confirmed. " + RULE)
        changes = index_changeset(prepare_merge(hub, plan, store=store), embed, 3)
        refresh_candidates(store, changes)
        return changes

    first, second = prepare("first"), prepare("second")
    db.commit(store, first)
    assert not db.commit(store, second).get("entries_failed")
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT user_ids, extra FROM project_entries WHERE id=%s", (target[0],))
        row = cur.fetchone()
    assert row["user_ids"][-2:] == ["first", "second"]
    assert row["extra"]["item_version"] == 1


@pytest.mark.parametrize("invalid", ["cycle", "objection", "resolution", "orphan"])
def test_unsafe_join_retries_instead_of_losing_the_ruling(invalid):
    hub = Mock()
    old = [
        db.event("root", 1),
        dict(db.event("vote", 2, 2), parent_decision_id="root"),
        db.event("unrelated", 1),
    ]
    new = [db.event("ruling", 3), db.event("other", 4)]
    target = {"objection": "vote", "orphan": "past"}.get(invalid, "root")
    if invalid == "objection":
        old[1]["parent_decision_id"] = "missing"
    if invalid == "orphan":
        old.append(dict(db.event("past", 1, 1), parent_decision_id="missing"))
    actions = [join("ruling", target), dict(db.change("other", "active"), write_type="create")]
    if invalid == "cycle":
        actions.append(db.change("root", "archived", "ruling"))
    matches = None
    if invalid == "resolution":
        matches = {"ruling": [{"id": "root", "pending": True}]}
    selection = (
        {"selection": {"ruling": "matched", "ruling:root": "resolve:root.c1"}} if matches else {}
    )
    hub.write.side_effect = [
        {"actions": actions, **selection},
        {
            **selection,
            "actions": [
                db.change("root", "archived", "ruling"),
                *([db.change("vote", "archived", "ruling")] if invalid != "objection" else []),
                dict(db.change("ruling", "active"), write_type="overwrite"),
            ],
        },
    ]
    changes = judge_batch(hub, old, new, history_matches=matches, isolate_actions=True)
    assert hub.write.call_count == 2
    retry = hub.write.call_args.args[2]
    assert retry["new_decisions"] == new[:1]
    assert "overwrite" in retry["validation_error"]
    assert changes["other"]["status"] == changes["ruling"]["status"] == 0
    assert changes["ruling"]["write_type"] == "overwrite"
    assert changes["root"]["status"] == 1
    if invalid == "objection":
        assert "vote" not in changes
    else:
        assert changes["vote"]["status"] == 1
    assert "unrelated" not in changes


def test_join_on_objection_with_bad_selection_can_retry_as_support():
    hub = Mock()
    old = [db.event("root", 1), dict(db.event("vote", 2, 2), parent_decision_id="root")]
    hub.write.side_effect = [
        {
            "selection": {"n": "matched", "n:vote": "join:vote.c1"},
            "actions": [join("n", "vote")],
        },
        {
            "selection": {"n": "matched", "n:root": "join:root.c1"},
            "actions": [join("n", "vote")],
        },
    ]
    changes = judge_batch(
        hub,
        old,
        [db.event("n", 3)],
        isolate_actions=True,
        history_matches={"n": [{"id": "root", "pending": True}]},
    )
    assert hub.write.call_count == 2
    assert changes["n"]["join"] == "vote"


def test_join_new_objection_in_same_batch_requires_live_parent():
    hub = Mock()
    hub.write.return_value = {
        "actions": [join("support", "vote"), db.change("vote", "conflict", "root")]
    }
    new = [db.event("vote", 2), db.event("support", 3)]
    result = judge_batch(hub, [db.event("root", 1)], new)
    assert result["support"]["join"] == "vote"
    assert result["vote"]["status"] == 2


@pytest.mark.parametrize("targets", [("a",), ("b", "a")])
def test_all_join_batch_must_retry_with_a_surviving_root(targets):
    hub = Mock()
    new = [db.event(key, i) for i, key in enumerate("ab"[: len(targets)], 1)]
    hub.write.side_effect = [
        {"actions": [join(row["id"], target) for row, target in zip(new, targets, strict=True)]},
        {"actions": [*db.active([], "a"), *[join(row["id"], "a") for row in new[1:]]]},
    ]
    changes = judge_batch(hub, [], new, isolate_actions=True)
    assert hub.write.call_count == 2
    assert changes["a"]["status"] == 0
    if len(targets) == 2:
        assert changes["b"] == {"join": "a"}


@pytest.mark.parametrize(
    ("existing", "incoming", "retry"),
    [
        ("Timeout 75 seconds", "Team approved 90 seconds", True),
        ("Timeout 75 seconds", "Team approved 1.5 minutes", True),
        ("Timeout 90 seconds", "I agree with 90000 ms", False),
        ("Timeout 90 seconds", "I agree", False),
        ("Timeout 90 seconds", "Keep 90 seconds, reject 75 seconds", False),
    ],
)
def test_join_checks_a_single_explicit_duration_before_appending(existing, incoming, retry):
    hub = Mock()
    hub.write.side_effect = [
        {"actions": [join("n", "root")]},
        {
            "actions": [
                db.change("root", "archived", "n"),
                dict(db.change("n", "active"), write_type="overwrite"),
            ]
        },
    ]
    changes = judge_batch(
        hub,
        [dict(db.event("root", 1), content=existing)],
        [dict(db.event("n", 2), content=incoming)],
        isolate_actions=True,
    )
    assert hub.write.call_count == (2 if retry else 1)
    if retry:
        assert "overwrite" in hub.write.call_args.args[2]["validation_error"]
        assert changes["root"]["status"] == 1
        assert changes["n"]["write_type"] == "overwrite"
    else:
        assert changes == {"n": {"join": "root"}}
