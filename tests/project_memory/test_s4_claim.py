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
