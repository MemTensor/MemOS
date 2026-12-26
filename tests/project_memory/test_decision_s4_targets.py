"""Real PostgreSQL interleavings for S4 Decision commits."""

import pytest

from memos.project_dbs import sql
from memos.project_memory.entry_groups import refresh_candidates
from tests.project_memory import test_decision_status as db
from tests.project_memory.test_decision_overwrite import overwrite


setup = db.setup


def create(old, key):
    return [dict(db.change(key, "active"), write_type="create")]


def prepare(store, plan, answer=create):
    changes = db.prepare(store, plan, answer)
    refresh_candidates(store, changes)
    return changes


def root_of(changes):
    return next(iter(changes["decision_batch"]["rows"]))


def fetch(store):
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT * FROM project_entries WHERE entry_type='decision' ORDER BY chat_time,id"
        )
        return {row["content"]: row for row in cur.fetchall()}


@pytest.mark.parametrize("top_k", [0, 4])
@pytest.mark.parametrize("concurrent", ["create", "bind", "delete"])
def test_create_does_not_wait_for_unrelated_commits(setup, monkeypatch, top_k, concurrent):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", str(top_k))
    store, _, _, _, space, _ = setup
    first = prepare(store, db.stage(store, space, "museum", 1, "Museum exhibition title"))
    if concurrent != "create":
        db.commit(store, first)
    later = prepare(store, db.stage(store, space, "floor", 2, "Flooring material: cork"))
    key = root_of(first)
    if concurrent == "create":
        db.commit(store, first)
    else:
        with store.transaction() as cur:
            if concurrent == "bind":
                cur.execute(sql.BIND_DECISION_TOPICS, (space, key, ["museum"], ["museum"]))
            else:
                cur.execute("DELETE FROM project_entries WHERE id=%s", (key,))
    assert not db.commit(store, later).get("entries_failed")
    assert fetch(store)["Flooring material: cork"]["status"] == 0


def test_busy_overwrite_goes_through_without_retry_or_rejudgment(setup, monkeypatch):
    store, _, _, _, space, _ = setup
    first = prepare(store, db.stage(store, space, "seed", 1, "pool"))
    db.commit(store, first)
    later = prepare(store, db.stage(store, space, "winner", 3, "new"), overwrite)
    monkeypatch.setattr(
        "memos.project_memory.entry_hot.reserved", lambda *a: {"decision:" + root_of(first)}
    )
    assert not db.commit(store, later).get("entries_failed")
    assert fetch(store)["pool"]["parent_decision_id"] == root_of(later)


@pytest.mark.parametrize(
    ("mode", "day", "expected"),
    [("fixed", 7, 1), ("latest", 2, 1), ("latest", 4, 3), ("latest", 5, 5), ("latest", 6, 5)],
)
def test_resolve_queued_target_as_of_message(setup, mode, day, expected):
    from memos.project_memory.decision_targets import resolve_target

    store, _, _, _, space, _ = setup
    keys = {}
    for when in (1, 3, 5):
        changes = prepare(
            store,
            db.stage(store, space, str(when), when, str(when)),
            create if when == 1 else overwrite,
        )
        keys[when] = root_of(changes)
        db.commit(store, changes)
    operation = {"target_mode": mode, "chat_time": db.event("edit", day)["chat_time"]}
    with store.transaction(readonly=True) as cur:
        assert resolve_target(cur, space, keys[1], operation) == keys[expected]
        assert resolve_target(cur, "other-space", keys[1], operation) == keys[1]


@pytest.mark.parametrize(
    ("seq", "conversation", "expected"),
    [
        (2, "thread", False),
        (3, "thread", True),
        (4, "thread", True),
        (1, "other", True),
        (None, "thread", True),
    ],
)
def test_ties_only_compare_original_sequences_in_same_conversation(
    setup, seq, conversation, expected
):
    from memos.project_memory.decision_targets import resolve_target

    store, _, _, _, space, _ = setup
    before = prepare(store, db.stage(store, space, "seed", 1, "old"))
    db.commit(store, before)
    plan = db.stage(store, space, "next", 3, "new")
    ep = plan["staging_episode"]
    ep["conversation_id"] = "thread"
    ep["drafts"][0]["message_seq"] = 3
    after = prepare(store, plan, overwrite)
    db.commit(store, after)
    operation = {
        "chat_time": db.event("edit", 3)["chat_time"],
        "conversation_id": conversation,
        "message_seq": seq,
    }
    with store.transaction(readonly=True) as cur:
        assert resolve_target(cur, space, root_of(before), operation) == root_of(
            after if expected else before
        )


def modify(old, key):
    source = old[0]["id"]
    return [db.change(source, "archived", key), dict(db.change(key, "active"), write_type="modify")]


def test_binding_does_not_change_modify_version(setup):
    store, _, _, _, space, _ = setup
    seed = prepare(store, db.stage(store, space, "pool", 1, "pool"))
    db.commit(store, seed)
    after = prepare(store, db.stage(store, space, "change", 3, "new"), modify)
    with store.transaction() as cur:
        cur.execute(sql.BIND_DECISION_TOPICS, (space, root_of(seed), ["docs"], ["docs"]))
    assert not db.commit(store, after).get("entries_failed")
    rows = fetch(store)
    assert rows["new"]["extra"]["item_version"] == 2
    assert rows["pool"]["status"] == 1


@pytest.mark.parametrize("race", ["busy", "modify", "overwrite"])
def test_modify_conflict_diagnostics_distinguish_queue_from_version(setup, monkeypatch, race):
    store, _, _, _, space, _ = setup
    seed = prepare(store, db.stage(store, space, "pool", 1, "pool"))
    db.commit(store, seed)
    after = prepare(store, db.stage(store, space, "change", 4, "new"), modify)
    if race == "busy":
        winner = seed
        monkeypatch.setattr(
            "memos.project_memory.entry_hot.reserved", lambda *a: {"decision:" + root_of(seed)}
        )
    else:
        winner = prepare(
            store,
            db.stage(store, space, "race", 2, "winner"),
            modify if race == "modify" else overwrite,
        )
        db.commit(store, winner)
    (failure,) = db.commit(store, after)["entries_failed"]
    assert failure["roots"] == [root_of(winner)]
    assert failure["entry_ids"] == [root_of(after)]
    assert failure["write_type"] == "modify"
    assert failure["decision_edit"]["source"] == root_of(winner)
    assert failure["expected_version"] == 1
    assert failure["actual_version"] == (2 if race == "modify" else 1)
    assert failure.get("deferred", False) == (race != "modify")
    assert "new" not in fetch(store)


def test_locked_projection_uses_the_logical_version_without_reading_all_sources():
    from unittest.mock import Mock

    from memos.project_memory.decision_status import _read

    cur = Mock()
    cur.fetchall.return_value = [{"id": "d", "version": 7, "status": 0}]
    assert _read(cur, "scope", ["d"], lock=True, selected=[])[0]["version"] == 7
    cur.execute.assert_called_once()


@pytest.mark.parametrize(("mode", "day"), [("latest", 2), ("fixed", 6)])
def test_modify_stays_on_history_when_later_overwrite_wins(setup, mode, day):
    store, _, _, _, space, _ = setup
    seed = prepare(store, db.stage(store, space, "pool", 1, "pool"))
    db.commit(store, seed)

    def edit(old, key):
        archive, action = modify(old, key)
        return [
            archive,
            dict(action, target_mode=mode, updated_content="pool 16", inherit_from=[old[0]["id"]]),
        ]

    waiting = prepare(store, db.stage(store, space, "later", day, "pool 16"), edit)
    current = prepare(store, db.stage(store, space, "current", 4, "pool 24"), overwrite)
    db.commit(store, current)
    assert not db.commit(store, waiting).get("entries_failed")
    rows = fetch(store)
    assert rows["pool 16"]["status"] == rows["pool"]["status"] == 1
    assert rows["pool 16"]["parent_decision_id"] == root_of(current)
    assert rows["pool 16"]["extra"]["item_version"] == 2
    assert rows["pool 16"]["extra"]["sources"][-1]["quote"] == "pool"
    assert rows["pool 24"]["status"] == 0 and rows["pool 24"]["extra"]["item_version"] == 1


def revised(text):
    def answer(old, key):
        archive, action = modify(old, key)
        return [archive, dict(action, updated_content=text, inherit_from=[old[0]["id"]])]

    return answer


@pytest.mark.parametrize("racer", ["modify", "overwrite"])
@pytest.mark.parametrize("overlap", [False, True])
def test_rebase_edits_once_on_exact_clause_only(setup, monkeypatch, overlap, racer, caplog):
    from unittest.mock import Mock

    from memos.project_memory.add_index import index_changeset
    from memos.project_memory.add_merge import prepare_merge

    caplog.set_level("INFO")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    store, _, _, _, space, _ = setup
    seed = prepare(store, db.stage(store, space, "seed", 1, "Exports: staff; validity: 1 day"))
    db.commit(store, seed)
    plan = db.stage(store, space, "edit", 3, "validity: 3 days")
    waiting = prepare(store, plan, revised("Exports: staff; validity: 3 days"))
    existing = "Exports: auditors; validity: " + ("10 days" if overlap else "1 day")
    winner = prepare(
        store,
        db.stage(store, space, "racer", 2, existing),
        modify if racer == "modify" else overwrite,
    )
    db.commit(store, winner)
    (failure,) = db.commit(store, waiting)["entries_failed"]
    plan["staging_episode"]["drafts"][0]["decision_edit"] = failure["decision_edit"]
    hub = Mock()
    merged = "Exports: auditors; validity: 3 days"
    if overlap:
        hub.write.side_effect = lambda scope, prompt, inputs: {
            "actions": revised(merged)(
                inputs["existing_decisions"], inputs["new_decisions"][0]["id"]
            ),
            "partial_replacements": [],
        }
    retry = index_changeset(
        prepare_merge(hub, plan, store=store), lambda texts: [[0.1, 0.2, 0.3] for _ in texts], 3
    )
    assert hub.write.call_count == int(overlap)
    assert ("s4_modify_model_retry" if overlap else "s4_modify_reuse") in caplog.text
    with store.transaction() as cur:
        assert not db.commit_changeset(cur, "edit", retry, key="edit:2").get("entries_failed")
    rows = fetch(store)
    assert rows[merged]["status"] == 0
    assert rows[merged]["extra"]["sources"][-1]["quote"] == existing
    assert rows[merged]["extra"]["item_version"] == (3 if racer == "modify" else 2)
    assert all(
        row["parent_decision_id"] == root_of(retry) for row in rows.values() if row["status"] == 1
    )


@pytest.mark.parametrize(
    "latest", ["Days: 11; X", "Days: 1; Days: 1", "Days: 1.5; X", "No Days: 1; X"]
)
def test_rebase_requires_one_complete_unchanged_clause(latest):
    from memos.project_memory.decision_rebase import rebase_content

    assert rebase_content("Days: 1; A", "Days: 3; A", latest) is None


@pytest.mark.parametrize("busy", [False, True])
def test_rewritten_content_waits_for_modify_lane(setup, monkeypatch, busy):
    from unittest.mock import Mock

    store, _, _, _, space, _ = setup
    first = prepare(store, db.stage(store, space, "seed", 1, "Blue pool, closed Mondays"))
    db.commit(store, first)
    plan = db.stage(store, space, "later", 2, "Now closed Fridays")
    hub = Mock()
    full = "Blue pool, closed Fridays"

    def reply(scope, prompt, data):
        old = data["existing_decisions"]
        key = data["new_decisions"][0]["id"]
        actions = modify(old, key)
        if "validation_error" in data:
            actions[1].update(
                write_type="modify", updated_content=full, inherit_from=[old[0]["id"]]
            )
        else:
            actions[1].update(updated_content="pool", inherit_from=["missing"])
        return {"actions": actions, "partial_replacements": []}

    hub.write.side_effect = reply
    changes = db.prepare_merge(hub, plan, store=store)
    assert hub.write.call_count == 2
    refresh_candidates(store, changes)
    changes = db.index_changeset(changes, lambda texts: [[0.1, 0.2, 0.3] for _ in texts], 3)
    if busy:
        monkeypatch.setattr(
            "memos.project_memory.entry_hot.reserved", lambda *a: {"decision:" + root_of(first)}
        )
    receipt = db.commit(store, changes)
    rows = fetch(store)
    if busy:
        (failure,) = receipt["entries_failed"]
        assert failure["write_type"] == "modify" and failure["deferred"]
        assert failure["decision_edit"]["after"] == full
        assert full not in rows and rows["Blue pool, closed Mondays"]["status"] == 0
    else:
        assert rows[full]["status"] == 0 and rows[full]["embedding"] is not None
        assert rows["Blue pool, closed Mondays"]["status"] == 1
        assert rows[full]["extra"]["draft_content"] == "Now closed Fridays"
