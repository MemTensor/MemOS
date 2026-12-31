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
        # Both January staging jobs and November Experience drafts amend these cards.
        for key in "XY":
            cur.execute(
                """INSERT INTO project_entries
                (id, topic_ids, space_id, entry_type, content, chat_time, extra)
                VALUES (%s,%s,%s,'experience','pool','2025-12-31 00:00:00+00',%s::jsonb)""",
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


def prepare(
    store,
    space,
    did,
    *replies,
    topics="A",
    sibling=None,
    conversation_id=None,
    draft=None,
    retry=None,
):
    plan = plan_with()
    plan.update(space_id=space, attachment={"created_topic_ids": []})
    plan["assignments"] = plan["assignments"][: len(topics)]
    plan["entry_routes"] = {did: list(topics)}
    snapshots = {r["id"]: r for r in store.read_topics(space)}
    for assign, tid in zip(plan["assignments"], topics, strict=True):
        assign["topic"] = snapshots[tid]
        ep = assign["episodes"][0]
        ep.update(space_id=space, conversation_id=conversation_id or did)
        ep["drafts"][0].update(draft_id=did, **(draft or {}))
        if revision := replies[0].get("target_revision_id"):
            ep["drafts"][0]["quote"] = f"仅处理指定经验版本 {revision}"
        if sibling:
            ep["drafts"].append({**ep["drafts"][0], "draft_id": "zzz"})
            plan["entry_routes"]["zzz"] = list(topics)
    calls = iter([list(replies), [retry or sibling]])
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
    failures = write(cards, stale)
    assert bool(failures) is changed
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


def share(store):
    with store.transaction() as cur:
        cur.execute("""UPDATE project_entries SET topic_ids=ARRAY['A','B'] WHERE id='X'""")


def under(store, topic):
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE id <> 'Y' AND %s=ANY(topic_ids)", (topic,))
        (row,) = cur.fetchall()
        return row


@pytest.mark.parametrize(("topics", "scope"), [("A", "A"), ("AB", "B")])
def test_split_updates_only_its_assigned_topics(cards, space, topics, scope):
    share(cards)
    reply = change(why="仅此项目")
    if topics == "AB":
        reply["topic_ids"] = [scope]
    changes = prepare(cards, space, "edit", reply, topics=topics)
    assert not write(cards, changes)
    original = under(cards, ({"A", "B"} - {scope}).pop())
    branch = under(cards, scope)
    assert original["id"] == "X" and not original["extra"]["card"]["why"]
    assert original["extra"]["item_version"] == 1
    assert branch["id"] != "X" and branch["extra"]["card"]["why"] == "仅此项目"
    assert branch["extra"]["item_version"] == 2
    assert len(branch["extra"]["history"]) == 1
    assert branch["extra"]["split_from"] == "X"


def test_busy_split_leaves_all_memberships_in_place(cards, space, monkeypatch):
    from memos.project_memory import entry_hot

    share(cards)
    monkeypatch.setattr(entry_hot, "reserved", lambda *_: {"experience:X"})
    changes = prepare(cards, space, "edit", change(why="仅此项目"), change("Y", why="独立"))
    (failure,) = write(cards, changes)
    assert failure["roots"] == failure["entry_ids"] == ["X"]
    assert failure["deferred"]
    assert under(cards, "A")["id"] == under(cards, "B")["id"] == "X"
    assert stored(cards, "Y")["extra"]["card"]["why"] == "独立"


def test_stale_scoped_edit_is_retried_on_the_existing_branch(cards, space):
    share(cards)
    edit = prepare(cards, space, "edit", change(why="仅此项目"))
    stale = prepare(cards, space, "stale", change(failed_attempt="失败案例"))
    assert not write(cards, edit)
    branch = under(cards, "A")
    (failure,) = write(cards, stale)
    assert failure["roots"] == failure["entry_ids"] == [branch["id"]]
    assert failure["draft_ids"] == ["stale"]
    assert stale["draft_entries"]["stale"]["modifications"] == {branch["id"]: "X"}
    assert stored(cards, "X")["extra"]["item_version"] == 1
    assert not under(cards, "A")["extra"]["card"]["failed_attempt"]


def test_two_disjoint_modifications_of_a_shared_card_are_independent(cards, space):
    share(cards)
    a = prepare(cards, space, "a", change(why="适用 A"), topics="A")
    b = prepare(cards, space, "b", change(why="适用 B"), topics="B")
    assert not write(cards, a)
    assert not write(cards, b)
    assert under(cards, "A")["extra"]["card"]["why"] == "适用 A"
    assert under(cards, "B")["extra"]["card"]["why"] == "适用 B"


def test_split_authorizes_new_evidence_without_requiring_historical_episode(
    cards, space, monkeypatch
):
    from memos.project_memory import add_commit

    share(cards)
    assert not write(cards, prepare(cards, space, "proof", action("X"), topics="AB"))
    changes = prepare(cards, space, "scoped", change(why="局部"))
    (edit,) = changes["topics"]
    (child,) = edit["append"]["experiences"]
    child["sources"][0]["segment_id"] = "a-previous-episode"
    eid = child["sources"][-1]["segment_id"]
    plan = {
        "attachment": changes["attachment"],
        "assignments": [{"topic": {"id": "A"}, "episodes": [{"id": eid}]}],
    }
    monkeypatch.setattr(
        add_commit, "load_episode", lambda *args, **kwargs: {"space_id": space, "topic_ids": ["A"]}
    )
    with cards.transaction() as cur:
        assert eid in add_commit._bound_episodes(cur, changes, plan)
        branch = next(x for x in edit["topic"]["experiences"] if x.get("split_from"))
        branch["sources"][-1]["segment_id"] = "unauthorized"
        with pytest.raises(add_commit.EpisodeFenceError):
            add_commit._bound_episodes(cur, changes, plan)


def test_invalid_branch_scope_cannot_insert_a_copy_or_change_shared_card(cards, space):
    share(cards)
    changes = prepare(cards, space, "local", {**change(why="仅限 A"), "topic_ids": ["C"]})
    assert not write(cards, changes)
    assert changes["draft_entries"]["local"]["entries"] == []
    assert changes["draft_entries"]["local"]["dropped"]
    with cards.transaction(readonly=True) as cur:
        cur.execute("SELECT id FROM project_entries ORDER BY id")
        assert [r["id"] for r in cur.fetchall()] == ["X", "Y"]
    assert stored(cards, "X")["extra"]["item_version"] == 1
    assert under(cards, "B")["id"] == "X"


def test_two_deferred_edits_do_not_turn_queue_wait_into_a_conflict(cards, space, monkeypatch):
    from memos.project_memory import entry_hot

    monkeypatch.setattr(entry_hot, "reserved", lambda *_: {"experience:X"})
    edits = prepare(
        cards, space, "first", change(why="补充"), sibling=change(failed_attempt="失败")
    )
    failures = write(cards, edits)
    assert len(failures) == 2
    assert all(f.get("deferred") for f in failures)
    assert stored(cards)["extra"]["item_version"] == 1


def test_simultaneous_confirmation_writers_keep_all_sources(cards, space):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    plans = [prepare(cards, space, str(i), action("X")) for i in range(24)]
    ready = Barrier(6, timeout=15)

    def publish(changes):
        ready.wait()
        return write(cards, changes)

    with ThreadPoolExecutor(max_workers=6) as pool:
        assert not any(pool.map(publish, plans))
    row = stored(cards)
    assert row["extra"]["item_version"] == 1
    assert row["version"] == 25
    assert len({s["conversation_id"] for s in row["extra"]["sources"]}) == 24
    assert len(row["extra"]["history"]) == 24


def test_external_change_cannot_match_a_sibling_virtual_version(cards, space):
    edits = prepare(
        cards, space, "first", change(why="补充"), sibling=change(failed_attempt="失败")
    )
    assert not write(cards, prepare(cards, space, "outside", change(why="外部")))
    failures = write(cards, edits)
    assert len(failures) == 2
    assert all((f["expected_version"], f["actual_version"]) == (1, 2) for f in failures)
    assert stored(cards)["extra"]["item_version"] == 2
    assert stored(cards)["extra"]["card"]["why"] == "外部"


def test_repeated_pins_accumulate_historical_confirmations_without_following_an_edit(cards, space):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from memos.project_memory.experience_history import select
    from memos.project_memory.merge_experience import _card_from

    reply = {**action("X"), "target_revision_id": "X@0"}
    plans = [prepare(cards, space, str(i), reply) for i in range(12)]
    assert not write(cards, prepare(cards, space, "new", change(apply_steps="新方法")))
    ready = Barrier(4, timeout=15)

    def publish(changes):
        ready.wait()
        return write(cards, changes)

    with ThreadPoolExecutor(max_workers=4) as pool:
        assert not any(pool.map(publish, plans))
    update = {**change(apply_steps="旧方法的修正"), "target_revision_id": "X@0"}
    assert not write(cards, prepare(cards, space, "fix", update))
    assert not write(cards, prepare(cards, space, "last", reply))
    row = next(r for r in cards.read_topics(space)[0]["experiences"] if r["id"] == "X")
    current = _card_from(row, {"space_id": space}, "A")
    assert current.apply_steps == "新方法"
    assert len(current.sources) == 1 and current.version == 2
    original = select(current, "X@0")
    assert original.apply_steps == "检查连接池" and original.version == 1
    assert len({s["conversation_id"] for s in original.sources}) == 13
    assert original.sources[-1]["conversation_id"] == "last"
    amended = select(current, current.history[-2]["revision_id"])
    assert amended.apply_steps == "旧方法的修正" and amended.version == 2
    assert len(amended.sources) == 13
    assert amended.sources[-1]["conversation_id"] == "fix"
    assert all("sources" not in version for version in current.history)


def test_split_authorizes_only_new_historical_revision_witnesses(cards, space, monkeypatch):
    from copy import deepcopy

    from memos.project_memory import add_commit

    share(cards)
    assert not write(
        cards, prepare(cards, space, "seed", change(apply_steps="新方法"), topics="AB")
    )
    pinned = {**action("X"), "target_revision_id": "X@0"}
    assert not write(cards, prepare(cards, space, "proof", pinned, topics="AB"))
    edit = {**change(apply_steps="仅 A 适用的旧方法修订"), "target_revision_id": "X@0"}
    changes = prepare(cards, space, "local", edit)
    (proposal,) = changes["topics"]
    (child,) = proposal["append"]["experiences"]
    eid = child["history"][-1]["source"]["segment_id"]
    assert child["history"][-2]["source"]["segment_id"] == eid
    plan = {
        "attachment": changes["attachment"],
        "assignments": [{"topic": {"id": "A"}, "episodes": [{"id": eid}]}],
    }
    monkeypatch.setattr(
        add_commit, "load_episode", lambda *args, **kwargs: {"space_id": space, "topic_ids": ["A"]}
    )
    with cards.transaction() as cur:
        assert eid in add_commit._bound_episodes(cur, changes, plan)
        for invalid in ("other-episode", "mixed", "missing", "expanded", "wrong-owner"):
            forged = deepcopy(changes)
            branch = next(
                row for row in forged["topics"][0]["topic"]["experiences"] if row.get("split_from")
            )
            if invalid == "other-episode":
                branch["history"][-1]["source"]["segment_id"] = "unauthorized"
            elif invalid == "mixed":
                branch["sources"].append({"segment_id": "unauthorized"})
            elif invalid == "missing":
                branch["history"][-1].pop("source")
            elif invalid == "expanded":
                branch["topic_ids"] = ["A", "B"]
            else:
                branch["topic_ids"] = ["B"]
            with pytest.raises(add_commit.EpisodeFenceError, match="split exceeds"):
                add_commit._bound_episodes(cur, forged, plan)
    assert not write(cards, changes)
    a, b = (under(cards, tid)["extra"] for tid in "AB")
    assert a["card"] == b["card"]
    assert a["sources"] == b["sources"]
    assert a["item_version"] == b["item_version"] == 2
    assert a["history"][:-1] == b["history"]
    assert a["history"][-1]["card"]["apply_steps"] == "仅 A 适用的旧方法修订"


def waiting_split(cards, space, monkeypatch):
    from memos.project_memory import entry_hot
    from memos.project_memory.entry_progress import advance_plan

    share(cards)
    pending = prepare(cards, space, "waiter", change(why="排队更新"))
    with monkeypatch.context() as m:
        m.setattr(entry_hot, "reserved", lambda *_: {"experience:X"})
        (failure,) = write(cards, pending)
    assert failure["deferred"]
    plan = plan_with()
    plan.update(
        space_id=space, attachment={"created_topic_ids": []}, entry_routes={"waiter": ["A"]}
    )
    plan["assignments"] = plan["assignments"][:1]
    ep = plan["assignments"][0]["episodes"][0]
    ep.update(space_id=space, conversation_id="waiter")
    ep["drafts"][0]["draft_id"] = "waiter"
    return advance_plan(plan, pending, [failure])


@pytest.mark.parametrize("overlap", [False, True])
@pytest.mark.parametrize("unfiled", [False, True])
def test_queued_edit_follows_topic_split_before_refresh(
    cards, space, monkeypatch, overlap, unfiled
):
    from memos.project_memory.add_attachment import refresh_topic_plan

    plan = waiting_split(cards, space, monkeypatch)
    if unfiled:
        plan["staging_episode"] = plan["assignments"].pop()["episodes"][0]
        plan.pop("attachment")
    # The queue head forks the shared row while the follower still has an edit for X.
    previous = change(why="先更新") if overlap else change(failed_attempt="先更新")
    assert not write(cards, prepare(cards, space, "leader", previous))
    branch = under(cards, "A")["id"]
    hub = Hub(lambda ids: [change(ids[0], why="排队更新")])
    retry = prepare_merge(hub, refresh_topic_plan(cards, plan), store=cards)
    assert not write(cards, retry)
    assert not under(cards, "B")["extra"]["card"]["why"]
    assert under(cards, "A")["extra"]["card"]["why"] == "排队更新"
    assert retry["draft_entries"]["waiter"]["modifications"] == {branch: "X"}
    assert hub.batches == ([[branch]] if overlap else [])
    assert under(cards, "A")["extra"]["split_from"] == "X"


@pytest.mark.parametrize("missing", ["scope", "branch", "origin", "destination"])
def test_unresolved_split_cannot_redirect_to_another_topic(cards, space, monkeypatch, missing):
    from memos.project_memory.add_attachment import refresh_topic_plan

    plan = waiting_split(cards, space, monkeypatch)
    assert not write(cards, prepare(cards, space, "leader", change(why="先更新")))
    branch = under(cards, "A")["id"]
    if missing in ("scope", "destination"):
        ep = plan["assignments"][0]["episodes"][0]
        ep["drafts"][0]["experience_actions"]["X"].pop(
            "split_topics" if missing == "scope" else "destination_id"
        )
    else:
        with cards.transaction() as cur:
            if missing == "branch":
                cur.execute("DELETE FROM project_entries WHERE id=%s", (branch,))
            else:
                cur.execute(
                    "UPDATE project_entries SET extra=extra-'split_from' WHERE id=%s", (branch,)
                )
    hub = Hub(lambda ids: [change(ids[0], why="排队更新")])
    retry = prepare_merge(hub, refresh_topic_plan(cards, plan), store=cards)
    assert not write(cards, retry)
    assert not under(cards, "B")["extra"]["card"]["why"]
    assert not hub.batches
    assert retry["draft_entries"]["waiter"]["dropped"]


def test_queued_edit_can_still_create_its_branch_if_no_split_yet(cards, space, monkeypatch):
    from memos.project_memory.add_attachment import refresh_topic_plan

    plan = waiting_split(cards, space, monkeypatch)
    retry = prepare_merge(
        Hub(lambda _: pytest.fail("unchanged draft")), refresh_topic_plan(cards, plan), store=cards
    )
    assert not write(cards, retry)
    assert under(cards, "B")["id"] == "X"
    assert not under(cards, "B")["extra"]["card"]["why"]
    assert under(cards, "A")["extra"]["card"]["why"] == "排队更新"


def test_rewrite_preserves_initial_topic_scope_when_model_only_returns_text(cards, space):
    share(cards)
    partial = {**action("X", "update"), "topic_ids": ["A"]}
    retry = {"target_id": "X", "card": {"apply_steps": "只更新 A"}}
    changes = prepare(cards, space, "local", partial, topics="AB", retry=retry)
    assert not write(cards, changes)
    assert under(cards, "A")["extra"]["card"]["apply_steps"] == "只更新 A"
    assert under(cards, "B")["extra"]["card"]["apply_steps"] == "检查连接池"


def test_invalid_rewrite_leaves_stored_card_and_version_unchanged(cards, space):
    before = stored(cards)
    first = action("X", "update")
    changes = prepare(cards, space, "edit", first, retry=first)
    assert not write(cards, changes)
    assert changes["draft_entries"]["edit"]["dropped"]
    assert stored(cards) == before


@pytest.mark.parametrize(
    "race", ["confirmation", "revision", "reused-id", "chronology", "deleted", "sibling"]
)
def test_rebased_experience_preserves_stale_draft_once_without_another_model_call(
    cards, space, race
):
    from memos.project_memory.add_attachment import refresh_topic_plan
    from memos.project_memory.entry_progress import advance_plan

    if race in {"revision", "reused-id"}:
        assert not write(cards, prepare(cards, space, "v1", change(why="已修复")))
        assert not write(cards, prepare(cards, space, "v2", change(why="再次修订")))
        revision = "X@1" if race == "revision" else "X@0"
        stale = prepare(cards, space, "pending", {**change(), "target_revision_id": revision})
        with cards.transaction() as cur:
            cur.execute(
                "UPDATE project_entries SET extra=extra-'history',version=version+1 WHERE id='X'"
            )
    else:
        replies = [action("X")]
        if race == "sibling":
            replies.append(action("Y"))
        stale = prepare(cards, space, "pending", *replies)
        if race == "chronology":
            with cards.transaction() as cur:
                cur.execute(
                    "UPDATE project_entries SET chat_time='2030-01-01',version=version+1 WHERE id='X'"
                )
        else:
            assert not write(cards, prepare(cards, space, "other", change(apply_steps="并行修订")))
    before = stored(cards)
    failures = write(cards, stale)
    assert len(failures) == 1 and failures[0]["draft_ids"] == ["pending"]
    assert stored(cards) == before
    plan = plan_with()
    plan.update(
        space_id=space, attachment={"created_topic_ids": []}, entry_routes={"pending": ["A"]}
    )
    plan["assignments"] = plan["assignments"][:1]
    ep = plan["assignments"][0]["episodes"][0]
    ep.update(space_id=space, conversation_id="pending")
    ep["drafts"][0]["draft_id"] = "pending"
    advance_plan(plan, stale, failures)
    assert not ep["drafts"][0]["committed"]
    if race == "deleted":
        with cards.transaction() as cur:
            cur.execute("DELETE FROM project_entries WHERE id='X'")
    hub = Hub(lambda ids: pytest.fail("Replay must use the extracted draft"))
    retry = prepare_merge(hub, refresh_topic_plan(cards, plan), store=cards)
    assert not write(cards, retry)
    keys = retry["draft_entries"]["pending"]["entries"]
    if race == "deleted":
        assert not keys and stored(cards) is None
    elif race == "sibling":
        assert not keys and len(stored(cards, "Y")["extra"]["sources"]) == 1
    else:
        (key,) = keys
        assert key not in ("X", "Y") and stored(cards) == before
        assert stored(cards, key)["extra"]["card"]["apply_steps"] == "先查连接池上限"
    advance_plan(plan, retry, [])
    assert ep["drafts"][0]["committed"]
