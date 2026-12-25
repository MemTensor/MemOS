"""Independent Experience operations with a real PostgreSQL write fence."""

import json

import pytest

from memos.project_memory.add_commit import _write_topics
from memos.project_memory.add_merge import prepare_merge
from tests.project_memory import test_add_store, test_add_topics
from tests.project_memory.test_experience_batches import Hub, action, plan_with
from tests.project_memory.test_experience_revisions import change


add_store = test_add_store.add_store
space = test_add_topics.space


@pytest.fixture
def cards(add_store, space):
    with add_store.transaction() as cur:
        for key in "AB":
            cur.execute(
                """INSERT INTO topics (id,space_id,topic_name,topic_summary,topic_description,
                first_chat_time,last_chat_time) VALUES (%s,%s,'dev','','',now(),now())""",
                (key, space),
            )
        for key in "XY":
            cur.execute(
                """INSERT INTO project_entries
                (id, topic_ids, space_id, entry_type, content, chat_time, extra)
                VALUES (%s,%s,%s,'experience','pool',now(),%s::jsonb)""",
                (
                    key,
                    ["A"],
                    space,
                    json.dumps(
                        {
                            "card": change()["card"],
                            "exp_status": "candidate",
                            "confidence": 0.5,
                            "signal": "none",
                            "item_version": 1,
                        }
                    ),
                ),
            )
    return add_store


def prepare(store, space, did, *replies, topics="A", sibling=None):
    plan = plan_with()
    plan.update(space_id=space, attachment={"created_topic_ids": []})
    plan["assignments"] = plan["assignments"][: len(topics)]
    plan["entry_routes"] = {did: list(topics)}
    snapshots = {r["id"]: r for r in store.read_topics(space)}
    for assign, tid in zip(plan["assignments"], topics, strict=True):
        assign["topic"] = snapshots[tid]
        ep = assign["episodes"][0]
        ep.update(space_id=space, conversation_id=did)
        ep["drafts"][0]["draft_id"] = did
        if sibling:
            ep["drafts"].append({**ep["drafts"][0], "draft_id": "zzz"})
            plan["entry_routes"]["zzz"] = list(topics)
    calls = iter([list(replies), [sibling]])
    return prepare_merge(Hub(lambda ids: next(calls)), plan, store=store)


def write(store, changes):
    with store.transaction() as cur:
        return _write_topics(cur, changes, {}, "2026-12-10T00:00:00Z", "commit")[2]


def stored(store, key="X"):
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE id=%s", (key,))
        return cur.fetchone()


def test_parallel_confirmations_keep_every_witness_and_do_not_block_modify(cards, space):
    confirmations = [prepare(cards, space, str(i), action("X")) for i in range(10)]
    modify = prepare(cards, space, "mod", change(why="池满"))
    for item in [*confirmations, modify]:
        assert write(cards, item) == []
    row = stored(cards)
    assert row["version"] == 12
    assert row["extra"]["item_version"] == 2
    assert len(row["extra"]["history"]) == 11
    assert len({s["conversation_id"] for s in row["extra"]["sources"]}) == 11
    assert row["extra"]["card"]["why"] == "池满"


def test_conflict_only_marks_the_stale_target(cards, space):
    stale = prepare(cards, space, "mod", change(why="池满"), change("Y", why="故障"))
    assert write(cards, prepare(cards, space, "new", change(failed_attempt="重启"))) == []
    (failure,) = write(cards, stale)
    assert failure["roots"] == failure["entry_ids"] == failure["required"] == ["X"]
    assert failure["draft_ids"] == ["mod"]
    assert failure["reason"] == "version_conflict"
    assert not failure.get("deferred")
    assert (failure["expected_version"], failure["actual_version"]) == (1, 2)
    assert failure["experience_actions"]["X"]["patch"] == {"why": "池满"}
    assert "input" not in failure["experience_actions"]["X"]
    assert stored(cards, "Y")["extra"]["card"]["why"] == "故障"


@pytest.mark.parametrize("changed", [False, True])
def test_confirmation_rechecks_only_attested_content(cards, space, changed):
    stale = prepare(cards, space, "cf", {**action("X"), "confirmed_fields": ["apply_steps"]})
    fields = {"apply_steps": "替换"} if changed else {"why": "补充"}
    assert write(cards, prepare(cards, space, "new", change(**fields))) == []
    assert write(cards, stale) == []
    data = stored(cards)["extra"]
    assert len(data["sources"]) == (1 if changed else 2)
    assert data["item_version"] == 2
    assert data["card"][next(iter(fields))] == next(iter(fields.values()))


def test_busy_only_postpones_modify_even_with_same_entry_sibling(cards, space, monkeypatch):
    from memos.project_memory import entry_hot

    monkeypatch.setattr(entry_hot, "reserved", lambda *_: {"experience:X"})
    changes = prepare(
        cards, space, "mod", change(why="池满"), change("Y", why="故障"), sibling=action("X")
    )
    (failure,) = write(cards, changes)
    assert failure["deferred"]
    assert failure["draft_ids"] == ["mod"]
    assert failure["roots"] == failure["entry_ids"] == ["X"]
    assert stored(cards, "Y")["extra"]["card"]["why"] == "故障"
    row = stored(cards)["extra"]
    assert row["item_version"] == 1 and not row["card"]["why"]
    assert [s["action"] for s in row["sources"]] == ["confirm"]


def test_membership_change_is_not_a_version_conflict(cards, space):
    changes = prepare(cards, space, "edit", change(why="池满"))
    with cards.transaction() as cur:
        cur.execute(
            "UPDATE project_entries SET topic_ids=ARRAY['A','B'],version=version+1 WHERE id='X'"
        )
    assert write(cards, changes) == []
    assert stored(cards)["extra"]["item_version"] == 2
    assert set(stored(cards)["topic_ids"]) == {"A", "B"}


def test_only_item_version_can_invalidate_an_edit(cards, space):
    changes = prepare(cards, space, "mod", change(why="池满"))
    with cards.transaction() as cur:
        cur.execute("""UPDATE project_entries SET extra=jsonb_set(extra,'{item_version}','7')
                       WHERE id='X'""")
    (failure,) = write(cards, changes)
    assert (failure["expected_version"], failure["actual_version"]) == (1, 7)
    assert stored(cards)["extra"]["item_version"] == 7


def test_pinned_confirmation_follows_its_archived_revision(cards, space):
    confirm = prepare(cards, space, "cf", {**action("X"), "target_revision_id": "X@0"})
    assert not write(cards, prepare(cards, space, "mod", change(apply_steps="新方法")))
    assert not write(cards, confirm)
    data = stored(cards)["extra"]
    assert [s["action"] for s in data["sources"]] == ["update"]
    assert data["card"]["apply_steps"] == "新方法"
    assert len(data["history"]) == 2
    assert data["history"][-1]["source"]["action"] == "confirm"
    assert data["history"][-1]["card"]["apply_steps"] == "检查连接池"
