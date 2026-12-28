"""S4 must not issue a lease or append an event until there is work to do."""

from datetime import timedelta

import pytest

from memos.project_dbs.item import AddStage
from memos.project_memory.add_store import json_value
from memos.project_memory.entry_hot import registration
from tests.project_memory import test_committed_retrieval as db_fixture
from tests.project_memory.test_decision_status import stage
from tests.project_memory.test_s4_claim import _put, _take
from tests.project_memory.test_s4_waiters import changes, failure


setup = db_fixture.setup


def _save(store, name, hot, plan=None):
    data = {"s4_hot": hot}
    if plan:
        data["topic_plan"] = plan
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET organize_result=organize_result||%s WHERE episode_id=%s",
            (json_value(data), name),
        )


def _state(store, name):
    with store.transaction() as cur:
        cur.execute(
            """SELECT lease_token,lease_until,stage_events,attempt,update_time,
            next_retry_time,organize_result FROM add_jobs WHERE episode_id=%s""",
            (name,),
        )
        return cur.fetchone()


def _release(store, name):
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET stage=5,organize_result='{}' WHERE episode_id=%s", (name,))


@pytest.mark.parametrize("kind", ["decision", "experience"])
@pytest.mark.parametrize("legacy", ["keys", "groups", "partial", "current"])
def test_delayed_head_never_leases_followers_even_during_repeated_polling(setup, kind, legacy):
    store, _, _, _, space, db = setup
    for index, name in enumerate(("head", "waiting")):
        stage(store, space, name, 1, "edit")
        op = failure("a", "modify", entry_type=kind)
        hot = registration(changes(), [op], 0)
        hot["entered"] = index + 1
        if legacy in ("keys", "groups"):
            hot = {
                "keys": hot["keys"],
                "until": 0,
                "groups": [] if legacy == "keys" else hot["groups"],
            }
        if legacy == "partial":
            hot["queue_only"] = False
            hot.pop("routes", None)
        plan = {"staging_episode": {"drafts": [{"draft_id": "d", "retry_entry_ids": ["a"]}]}}
        _save(store, name, hot, plan)
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET accept_time=now()-interval '1 hour', "
            "next_retry_time=now()+interval '1 hour' WHERE episode_id='head'"
        )
    before = _state(store, "waiting")
    _put(store, space, "unrelated", ["b"], 99)
    assert _take(db).episode_id == "unrelated"
    for i in range(11):
        assert (
            db.claim_job(
                AddStage.ORGANIZE_ENTRIES,
                timedelta(seconds=90),
                user_inflight_limit=4 if i % 2 else None,
            )
            is None
        )
    assert _state(store, "waiting") == before
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET next_retry_time=NULL WHERE episode_id='head'")
    assert _take(db).episode_id == "head"
    assert _take(db) is None
    _release(store, "head")
    assert _take(db).episode_id == "waiting"


@pytest.mark.parametrize("independent", [False, True])
def test_one_operation_needs_all_roots_but_separate_operations_can_progress(setup, independent):
    store, _, _, _, space, db = setup
    _put(store, space, "head", ["a"], 1)
    stage(store, space, "other", 1, "edit")
    ops = (
        [failure("a"), failure("b")]
        if independent
        else [failure("a", roots=["a", "b"], entry_ids=["a", "b"])]
    )
    hot = registration(changes(), ops, 0)
    hot["entered"] = 2
    _save(
        store,
        "other",
        hot,
        {"staging_episode": {"drafts": [{"draft_id": "d", "retry_entry_ids": ["a", "b"]}]}},
    )
    assert _take(db).episode_id == "head"
    if not independent:
        assert _take(db) is None
        _release(store, "head")
    assert _take(db).episode_id == "other"


@pytest.mark.parametrize("action", ["overwrite", "join"])
def test_legacy_non_edit_does_not_reserve_a_queue(setup, action):
    store, _, _, _, space, db = setup
    stage(store, space, "prior", 1, "other")
    _save(
        store,
        "prior",
        {
            "keys": ["decision:a"],
            "groups": [{"failure": failure("a", action, entry_type="decision"), "drafts": {}}],
        },
    )
    assert _take(db).episode_id == "prior"
    stage(store, space, "later", 1, "edit")
    _save(
        store, "later", registration(changes(), [failure("a", "modify", entry_type="decision")], 0)
    )
    assert _take(db).episode_id == "later"


@pytest.mark.parametrize("sibling", ["open", "committed", "omitted", "overview", "same_draft"])
def test_partial_receipt_only_allows_real_work(setup, sibling):
    store, _, _, _, space, db = setup
    _put(store, space, "prior", ["a"], 1)
    stage(store, space, "waiting", 1, "edit")
    other = failure("b", draft_ids=["other"])
    hot = registration(changes(), [failure(), other], 0)
    hot.update(entered=2, queue_only=False)
    draft = {"draft_id": "d", "retry_entry_ids": ["a"]}
    if sibling == "same_draft":
        draft["retry_entry_ids"].append("c")
    drafts = [draft]
    if sibling in {"open", "committed"}:
        drafts.append({"draft_id": "other", "committed": sibling == "committed"})
    plan = {
        "attachment": {"owner": "waiting"},
        "assignments": [{"overview_done": sibling != "overview", "episodes": [{"drafts": drafts}]}],
    }
    _save(store, "waiting", hot, plan)
    assert _take(db).episode_id == "prior"
    if sibling in {"committed", "omitted"}:
        assert _take(db) is None
        _release(store, "prior")
    assert _take(db).episode_id == "waiting"


def test_concurrent_pollers_cannot_take_an_expired_waiting_lease(setup):
    from concurrent.futures import ThreadPoolExecutor

    store, _, _, _, space, db = setup
    _put(store, space, "first", ["a"], 1)
    _put(store, space, "second", ["a"], 2)
    with store.transaction() as cur:
        cur.execute("""UPDATE add_jobs SET lease_token='old',lease_until=now()-interval '1 minute'
                       WHERE episode_id='second'""")
    before = _state(store, "second")
    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = list(pool.map(_take, [db] * 12))
    assert [job.episode_id for job in jobs if job] == ["first"]
    assert before == _state(store, "second")
    _release(store, "first")
    job = _take(db)
    assert job.episode_id == "second" and job.lease_token != "old"
    assert _state(store, "second")["organize_result"]["s4_expirations"] == 1


def test_legacy_raw_key_does_not_follow_history_on_its_own(setup):
    from tests.project_memory.test_decision_s4_targets import modify, prepare, root_of
    from tests.project_memory.test_decision_status import commit
    from tests.project_memory.test_s4_claim import _queue_decision

    store, _, _, _, space, db = setup
    seed = prepare(store, stage(store, space, "seed", 1, "pool"))
    commit(store, seed)
    tip = prepare(store, stage(store, space, "move", 2, "capacity"), modify)
    commit(store, tip)
    stage(store, space, "legacy", 3, "edit")
    _save(store, "legacy", {"keys": ["decision:" + root_of(seed)]})
    _queue_decision(store, space, root_of(seed), 1, "old", historical_ref=True)
    _queue_decision(store, space, root_of(tip), 2, "live")
    assert _take(db).episode_id == "legacy"
    assert _take(db).episode_id == "live"
    assert _take(db) is None
    _release(store, "legacy")
    assert _take(db).episode_id == "old"


def test_missing_time_does_not_prevent_unrelated_work(setup):
    store, _, _, _, space, db = setup
    stage(store, space, "first", 1, "edit")
    hot = registration(
        changes(), [failure("a", "modify", entry_type="decision", chat_time="unknown")], 0
    )
    _save(store, "first", hot)
    _put(store, space, "second", ["b"], 2)
    assert _take(db).episode_id == "first"
    assert _take(db).episode_id == "second"


def test_publishing_a_sibling_preserves_the_waiting_decision_route():
    from memos.project_memory.entry_publish import _hot_progress

    op = failure(
        "a",
        "modify",
        entry_type="decision",
        target_mode="latest",
        chat_time="2026-03-04T12:00:00Z",
        conversation_id="room",
        message_seq=3,
    )
    hot = registration(changes(), [op], 0)
    next_ = _hot_progress(hot, {"draft_entries": {"other": {"entries": ["b"]}}}, [], 20)
    assert next_["routes"] == hot["routes"]


def _formation(store, space, name, entered, *, other=False):
    stage(store, space, name, 1, "edit")
    plan = {
        "space_id": space,
        "attachment": {"owner": name, "key": "formation:" + name},
        "assignments": [
            {
                "overview_done": True,
                "episodes": [
                    {
                        "drafts": [
                            {"draft_id": "d", "retry_entry_ids": ["a", "b"] if other else ["a"]}
                        ]
                    }
                ],
            }
        ],
        "staged_updates": [],
    }
    ops = [failure()] + ([failure("b")] if other else [])
    hot = registration(changes(), ops, 0)
    hot["entered"] = entered
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET stage=5, organize_result=organize_result || %s WHERE episode_id=%s",
            (json_value({"formation_plan": plan, "s4_hot": hot}), name),
        )
    return plan


@pytest.mark.parametrize("force", [False, True])
def test_formation_does_not_issue_a_token_behind_an_s4_job(setup, force):
    from memos.project_memory.formation_run import FormationRun

    store, _, _, _, space, db = setup
    _put(store, space, "head", ["a"], 1)
    plan = _formation(store, space, "detached", 2)
    before = _state(store, "detached")
    for _ in range(11):
        run = FormationRun(store, plan)
        assert run.claim(force) == (None, "HOT_QUEUE_WAIT")
    assert _state(store, "detached") == before
    assert _take(db).episode_id == "head"
    _release(store, "head")
    run = FormationRun(store, plan)
    assert run.claim(force) == (plan, None)
    _put(store, space, "behind", ["a"], 3)
    assert _take(db) is None
    _release(store, "detached")
    assert _take(db).episode_id == "behind"


def test_formation_separate_operation_is_available_while_its_sibling_waits(setup):
    from memos.project_memory.formation_run import FormationRun

    store, _, _, _, space, _ = setup
    _put(store, space, "head", ["a"], 1)
    plan = _formation(store, space, "detached", 2, other=True)
    assert FormationRun(store, plan).claim(False) == (plan, None)


def test_waiting_formation_does_not_starve_an_earlier_queue_owner(setup, monkeypatch):
    from unittest.mock import Mock

    from memos.project_memory import add_runtime
    from memos.project_memory.formation_run import FormationRun

    store, _, _, _, space, _ = setup
    head = _formation(store, space, "first", 1)
    tail = _formation(store, space, "last", 2)
    monkeypatch.setattr(add_runtime, "pending_formation_plans", lambda *args: [tail, head])
    runtime = Mock()
    runtime._formation_batches.return_value = []
    taken = []

    def complete(plan, force):
        _, reason = FormationRun(store, plan).claim(force)
        if reason:
            return {"ran": False, "reason": reason}
        taken.append(plan["attachment"]["owner"])
        return {
            "ran": True,
            "staged": 1,
            "moved": {},
            "created_topic_ids": [],
            "topic_ids": [],
            "rejected": [],
            "formation_version": 1,
        }

    runtime._complete_formation.side_effect = complete
    add_runtime.EpisodeAddRuntime._form_locked(runtime, space, force=True)
    assert taken == ["first"]
    runtime._formation_batches.assert_not_called()


@pytest.mark.parametrize("release", ["published", "failed", "expired", "formation"])
def test_overview_fifo_uses_attachment_order_and_releases_independently(setup, release):
    store, _, _, _, space, db = setup
    for eid, start, topics in [("tail", 3, ["X"]), ("head", 1, ["X"]), ("peer", 2, ["X", "Y"])]:
        stage(store, space, eid, 1, "edit")
        _save(
            store,
            eid,
            {},
            {
                "attachment": {"owner": eid},
                "s4_started_at": start,
                "assignments": [{"topic": {"id": t}, "episodes": []} for t in topics],
            },
        )
    with store.transaction() as cur:
        cur.execute("""UPDATE add_jobs SET next_retry_time=now()+interval '1 hour'
                       WHERE episode_id='head'""")
        if release == "formation":
            cur.execute("""UPDATE add_jobs SET stage=5,
                organize_result=jsonb_build_object('formation_plan',organize_result->'topic_plan')
                WHERE episode_id='head'""")
    assert _take(db).episode_id == "peer"
    assert _take(db) is None
    with store.transaction() as cur:
        cur.execute("""UPDATE add_jobs SET organize_result=jsonb_set(organize_result,
            '{topic_plan,assignments,0,overview_done}', 'true') WHERE episode_id='peer'""")
        if release == "expired":
            cur.execute("""UPDATE add_jobs SET lease_until=now()-interval '1 second',
                lease_token='dead',next_retry_time=NULL WHERE episode_id='head'""")
        elif release == "failed":
            cur.execute("UPDATE add_jobs SET stage=6 WHERE episode_id='head'")
        elif release == "formation":
            cur.execute("""UPDATE add_jobs SET organize_result=organize_result ||
                '{"formation_run":{"failures":3}}' WHERE episode_id='head'""")
        else:
            cur.execute("""UPDATE add_jobs SET organize_result=jsonb_set(organize_result,
                '{topic_plan,assignments,0,overview_done}', 'true') WHERE episode_id='head'""")
    assert _take(db).episode_id == ("head" if release == "expired" else "tail")
    assert _take(db) is None


def test_replayed_earlier_job_cannot_displace_a_running_header_or_block_another_topic(setup):
    from memos.project_dbs import sql

    store, _, _, _, space, db = setup
    for eid, start in [("active", 3), ("replayed", 1), ("other", 2)]:
        stage(store, space, eid, 1, "edit")
        _save(
            store,
            eid,
            {},
            {
                "attachment": {"owner": eid},
                "s4_started_at": start,
                "assignments": [{"topic": {"id": "X"}, "episodes": []}],
            },
        )
        if eid == "active":
            token = _take(db).lease_token
            with store.transaction() as cur:
                cur.execute(
                    sql.HOT_HOLD,
                    (
                        json_value(
                            {
                                "s4_overview_holder": {
                                    "token": token,
                                    "fields": {"X": ["topic_summary", "topic_description"]},
                                }
                            }
                        ),
                        eid,
                        token,
                        token,
                    ),
                )
        if eid == "other":
            with store.transaction() as cur:
                cur.execute("""UPDATE add_jobs SET organize_result=organize_result ||
                    '{"s4_overview_holder":{"token":"old","fields":{"Y":["topic_summary"]}}}'
                    WHERE episode_id='other'""")
    assert _take(db) is None
    _release(store, "active")
    assert _take(db).episode_id == "replayed"


def test_formation_waits_for_s4_overview_without_charging_a_model_failure(setup):
    from memos.project_memory.formation_run import FormationRun

    store, _, _, _, space, db = setup
    for eid, start in [("episode", 1), ("batch", 2)]:
        stage(store, space, eid, 1, "edit")
        plan = {
            "space_id": space,
            "s4_started_at": start,
            "attachment": {"owner": eid, "key": eid},
            "assignments": [{"topic": {"id": "X"}, "episodes": []}],
        }
        _save(store, eid, {}, plan)
    with store.transaction() as cur:
        cur.execute("""UPDATE add_jobs SET stage=5,
            organize_result=jsonb_build_object('formation_plan',organize_result->'topic_plan')
            WHERE episode_id='batch'""")
    before = _state(store, "batch")
    for force in [True, False]:
        assert FormationRun(store, plan).claim(force) == (None, "OVERVIEW_QUEUE_WAIT")
    assert _state(store, "batch") == before
    assert _take(db).episode_id == "episode"
    _release(store, "episode")
    assert FormationRun(store, plan).claim(False) == (plan, None)


@pytest.mark.parametrize("late", [None, 1])
def test_successor_cannot_deadlock_a_recovered_or_reattached_predecessor(setup, late):
    store, _, _, _, space, db = setup
    for name, start, previous in [("A", 3, None), ("B", late, "A"), ("C", 2, "B")]:
        stage(store, space, name, 1, "edit")
        plan = {
            "attachment": {"owner": name},
            "assignments": [{"topic": {"id": "shared"}, "episodes": []}],
        }
        if start is not None:
            plan["s4_started_at"] = start
        _save(store, name, {}, plan)
        with store.transaction() as cur:
            cur.execute(
                "UPDATE add_jobs SET previous_episode_id=%s WHERE episode_id=%s", (previous, name)
            )
    for name in ("A", "B", "C"):
        assert _take(db).episode_id == name
        assert _take(db) is None
        _release(store, name)


@pytest.mark.parametrize("bridge", [None, "Y", "json_null", "sql_null", "array"])
def test_overview_order_keeps_predecessors_without_a_ticket_on_this_topic(setup, bridge):
    from memos.project_dbs import sql

    store, _, _, _, space, _ = setup
    # C entered before its predecessor was restored. Even with an intervening
    # staged or different-Topic job, C must inherit A's time and follow A.
    for eid, prior, start, tid in [
        ("A", None, 3, "X"),
        ("B", "A", 1, "Y" if bridge == "Y" else None),
        ("C", "B", 1, "X"),
        ("formation", None, 2, "X"),
    ]:
        stage(store, space, eid, 1, "edit")
        plan = {"s4_started_at": start, "assignments": []}
        if tid:
            plan.update(attachment={"owner": eid}, assignments=[{"topic": {"id": tid}}])
        if eid == "formation":
            plan["assignments"][0]["overview_fields"] = ["topic_summary"]
        with store.transaction() as cur:
            key = "formation_plan" if eid == "formation" else "topic_plan"
            result = json_value({key: plan})
            if eid == "B" and bridge in ("json_null", "sql_null", "array"):
                result = {"json_null": "null", "sql_null": None, "array": "[]"}[bridge]
            cur.execute(
                """UPDATE add_jobs SET previous_episode_id=%s,stage=%s,organize_result=%s::jsonb
                   WHERE episode_id=%s""",
                (prior, 5 if eid == "formation" else 4, result, eid),
            )

    def heads(owner):
        with store.transaction(readonly=True) as cur:
            cur.execute(sql.OVERVIEW_HEADS, (space, owner, owner))
            return {(row["tid"], row["field"]) for row in cur.fetchall()}

    assert heads("formation") == {("X", "topic_description")}
    assert heads("A") == {("X", "topic_summary")}
    assert not heads("C")
    expected = {("Y", "topic_summary"), ("Y", "topic_description")} if bridge == "Y" else set()
    assert heads("B") == expected


@pytest.mark.parametrize("formation", [False, True])
def test_overview_queue_rows_do_not_grow_with_assignment_drafts(setup, formation):
    from memos.project_dbs import sql

    store, _, _, _, space, _ = setup
    stage(store, space, "owner", 1, "edit")
    key = "formation_plan" if formation else "topic_plan"
    assignment = {"topic": {"id": "X"}, "episodes": []}
    plan = {"assignments": [assignment], "attachment": {"owner": "owner"}}

    def width():
        with store.transaction() as cur:
            cur.execute(
                "UPDATE add_jobs SET stage=%s,organize_result=%s WHERE episode_id='owner'",
                (5 if formation else 4, json_value({key: plan})),
            )
            cur.execute(
                f"""WITH RECURSIVE {sql._overview_queues("", scoped=True)}
                SELECT pg_column_size(j) AS bytes FROM active_jobs j""",
                (space, "owner"),
            )
            return cur.fetchone()["bytes"]

    small = width()
    assignment["episodes"] = [{"drafts": [{"content": "a" * 65536}]}]
    assert width() == small
