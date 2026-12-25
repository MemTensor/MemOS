"""DB queue head selection precedes the model and survives Worker replacement."""

from datetime import timedelta

from memos.project_dbs.item import AddStage
from memos.project_memory.add_store import json_value
from memos.project_memory.entry_hot import acquire, queues, registration
from tests.project_memory import test_committed_retrieval as db
from tests.project_memory.test_decision_status import stage
from tests.project_memory.test_s4_waiters import changes, failure


setup = db.setup


def _put(store, space, job, ids, entered, other=False):
    stage(store, space, job, 1, "Pool")
    failures = [failure(i) for i in ids]
    if other:
        failures.append(failure("c", reason="model_call_failed"))
    hot = registration(changes(), failures, 0)
    hot["entered"] = entered
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET organize_result=organize_result||%s WHERE episode_id=%s",
            (json_value({"s4_hot": hot}), job),
        )


def _take(project):
    return project.claim_job(AddStage.ORGANIZE_ENTRIES, timedelta(seconds=90))


def test_late_registration_skips_followers_before_claim_and_releases_queue(setup):
    store, _, _, _, space, db = setup
    _put(store, space, "follower", ["a"], 20)
    _put(store, space, "first", ["a"], 10)
    _put(store, space, "independent", ["b"], 30)
    first = _take(db)
    assert first.episode_id == "first"
    assert acquire(store, space, "first", first.lease_token, ["experience:a"], plan={})
    assert _take(db).episode_id == "independent"
    for _ in range(3):
        assert _take(db) is None
    with store.transaction() as cur:
        cur.execute("SELECT stage_events FROM add_jobs WHERE episode_id='follower'")
        assert not cur.fetchone()["stage_events"]
        cur.execute("UPDATE add_jobs SET stage=5, organize_result='{}' WHERE episode_id='first'")
    queues.release(space, first.lease_token)
    follower = _take(db)
    assert follower.episode_id == "follower"
    assert acquire(store, space, "follower", follower.lease_token, ["experience:a"], plan={})
    queues.release(space, follower.lease_token)
    assert not queues.held(space, follower.lease_token)


def test_another_key_or_unrelated_repair_still_claimable(setup):
    store, _, _, _, space, db = setup
    _put(store, space, "first", ["a"], 10)
    _put(store, space, "second", ["a", "b"], 20)
    _put(store, space, "third", ["a"], 30, True)
    assert [_take(db).episode_id for _ in range(3)] == ["first", "second", "third"]


def test_a_fixed_historical_queue_does_not_wake_on_each_claim(setup):
    from tests.project_memory.test_decision_overwrite import overwrite
    from tests.project_memory.test_decision_s4_targets import prepare, root_of
    from tests.project_memory.test_decision_status import commit

    store, _, _, _, space, db = setup
    seed = prepare(store, stage(store, space, "seed", 1, "pool"))
    commit(store, seed)
    root = root_of(seed)
    commit(store, prepare(store, stage(store, space, "replace", 2, "new value"), overwrite))
    for i, name in enumerate(("fixed", "also_fixed", "latest")):
        stage(store, space, name, 3, "edit")
        action = failure(
            "a",
            "modify",
            entry_type="decision",
            roots=[root],
            target_mode="latest" if name == "latest" else "fixed",
            chat_time="2026-01-03T12:00:00+00:00",
        )
        hot = registration(changes(), [action], 0)
        hot["entered"] = 10 + i
        with store.transaction() as cur:
            cur.execute(
                "UPDATE add_jobs SET organize_result=organize_result||%s WHERE episode_id=%s",
                (json_value({"s4_hot": hot}), name),
            )
    first = _take(db)
    assert first.episode_id == "fixed"
    assert acquire(store, space, "fixed", first.lease_token, ["decision:" + root], plan={})
    assert _take(db).episode_id == "latest"
    assert _take(db) is None
    queues.release(space, first.lease_token)


def test_late_model_reply_does_not_form_second_queue_for_same_edit_chain(setup):
    from tests.project_memory.test_decision_s4_targets import modify, prepare, root_of
    from tests.project_memory.test_decision_status import commit

    store, _, _, _, space, db = setup
    seed = prepare(store, stage(store, space, "seed", 1, "pool"))
    commit(store, seed)
    latest = seed
    for index in range(3):
        key = f"n{index}"
        latest = prepare(store, stage(store, space, key, index + 2, key), modify)
        commit(store, latest)
    for n, (name, prior) in enumerate([("early", seed), ("late", latest)]):
        stage(store, space, name, 7, "edit")
        action = failure(
            "a",
            "modify",
            entry_type="decision",
            roots=[root_of(prior)],
            target_mode="latest",
            chat_time="2026-01-07T12:00:00+00:00",
        )
        hot = registration(changes(), [action], 0)
        hot["entered"] = n + 1
        with store.transaction() as cur:
            cur.execute(
                "UPDATE add_jobs SET organize_result=organize_result||%s WHERE episode_id=%s",
                (json_value({"s4_hot": hot}), name),
            )
    assert _take(db).episode_id == "early"
    assert _take(db) is None
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET stage=5,organize_result='{}' WHERE episode_id='early'")
    assert _take(db).episode_id == "late"
