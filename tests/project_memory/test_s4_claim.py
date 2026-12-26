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
    hot = registration(changes(), failures, 0, now=entered)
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


def _queue_decision(store, space, root, entered, name, **options):
    stage(store, space, name, 5, "edit")
    action = failure("a", "modify", entry_type="decision", roots=[root], **options)
    hot = registration(changes(), [action], 0)
    hot["entered"] = entered
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET organize_result=organize_result||%s WHERE episode_id=%s",
            (json_value({"s4_hot": hot}), name),
        )


def test_topic_split_changes_only_the_affected_queue_before_claim(setup):
    from tests.project_memory.test_decision_overwrite import overwrite
    from tests.project_memory.test_decision_s4_targets import prepare, root_of
    from tests.project_memory.test_decision_s4_topics import shared_seed
    from tests.project_memory.test_decision_status import commit

    store, _, _, _, space, db = setup
    root = shared_seed(store, space)

    def scoped(old, key):
        retired, new = overwrite(old, key)
        return [retired, dict(new, target_topic_ids=["dev"])]

    split = prepare(store, stage(store, space, "change", 2, "API docs"), scoped)
    commit(store, split)
    dev = root_of(split)
    for pos, (name, topic, key) in enumerate(
        [
            ("legal", "legal", root),
            ("legal_next", "legal", root),
            ("dev", "dev", root),
            ("dev_next", "dev", root),
            ("dev_new", "dev", dev),
        ]
    ):
        _queue_decision(store, space, key, pos, name, topic_ids=[topic], target_mode="fixed")
    assert _take(db).episode_id == "legal"
    second = _take(db)
    assert second and second.episode_id == "dev"
    assert acquire(store, space, "dev", second.lease_token, ["decision:" + root], plan={})
    try:
        assert queues.held(space, second.lease_token) == ["decision:" + dev]
        assert _take(db) is None
    finally:
        queues.release(space, second.lease_token)


def test_named_history_is_independent_of_live_modify_chain(setup):
    from tests.project_memory.test_decision_s4_targets import modify, prepare, root_of
    from tests.project_memory.test_decision_status import commit

    store, _, _, _, space, db = setup
    seed = prepare(store, stage(store, space, "seed", 1, "pool"))
    commit(store, seed)
    new = prepare(store, stage(store, space, "change", 2, "capacity"), modify)
    commit(store, new)
    _queue_decision(store, space, root_of(new), 1, "live")
    _queue_decision(store, space, root_of(seed), 2, "fixed", historical_ref=True)
    _queue_decision(store, space, root_of(seed), 3, "follow")
    _queue_decision(store, space, root_of(seed), 4, "fixed_next", historical_ref=True)
    assert _take(db).episode_id == "live"
    second = _take(db)
    assert second and second.episode_id == "fixed"
    assert _take(db) is None


def test_waiting_experience_follows_only_its_verified_topic_split(setup):
    store, _, _, _, space, db = setup
    with store.transaction() as cur:
        cur.execute(
            """INSERT INTO project_entries
            (id,space_id,topic_ids,entry_type,content,chat_time,extra)
            VALUES ('b',%s,ARRAY['dev'],'experience','rule',now(),'{"split_from":"a"}')""",
            (space,),
        )
    _put(store, space, "original", ["a"], 1)
    for pos, (name, topic) in enumerate([("wrong", "legal"), ("dev", "dev"), ("dev2", "dev")]):
        stage(store, space, name, 1, "edit")
        op = failure(
            "a", experience_actions={"a": {"destination_id": "b", "split_topics": [topic]}}
        )
        hot = registration(changes(), [op], 0)
        hot["entered"] = pos + 2
        with store.transaction() as cur:
            cur.execute(
                "UPDATE add_jobs SET organize_result=organize_result||%s WHERE episode_id=%s",
                (json_value({"s4_hot": hot}), name),
            )
    _put(store, space, "changed", ["b"], 6)
    assert _take(db).episode_id == "original"
    second = _take(db)
    assert second and second.episode_id == "dev"
    assert acquire(store, space, "dev", second.lease_token, ["experience:a"], plan={})
    try:
        assert queues.held(space, second.lease_token) == ["experience:b"]
        assert _take(db) is None
    finally:
        queues.release(space, second.lease_token)


def test_overwrite_ties_route_before_claim_without_repeated_wakeups(setup):
    from tests.project_memory.test_decision_overwrite import overwrite
    from tests.project_memory.test_decision_s4_targets import prepare, root_of
    from tests.project_memory.test_decision_status import commit

    store, _, _, _, space, db = setup
    seed = prepare(store, stage(store, space, "seed", 1, "pool"))
    commit(store, seed)
    plan = stage(store, space, "overwrite", 3, "capacity")
    ep = plan["staging_episode"]
    ep["conversation_id"] = "thread"
    ep["drafts"][0]["message_seq"] = 4
    commit(store, prepare(store, plan, overwrite))
    for pos, (name, day, conv, seq) in enumerate(
        [
            ("old", 2, "thread", 9),
            ("before", 3, "thread", 3),
            ("same", 3, "thread", 4),
            ("different", 3, "other", 1),
            ("later", 4, "thread", 1),
        ]
    ):
        _queue_decision(
            store,
            space,
            root_of(seed),
            pos,
            name,
            target_mode="latest",
            chat_time=f"2026-01-{day:02d}T12:00:00+00:00",
            conversation_id=conv,
            message_seq=seq,
        )
    assert _take(db).episode_id == "old"
    assert _take(db).episode_id == "same"
    assert _take(db) is None


def test_publishing_another_conflict_keeps_head_ahead_of_new_waiter(setup):
    from memos.project_memory.entry_publish import _hot_progress

    store, _, _, _, space, db = setup
    _put(store, space, "first", ["a"], 10)
    _put(store, space, "follower", ["a"], 20)
    first = _take(db)
    assert first.episode_id == "first"
    previous = store.load_episode("first")["organize_result"]["s4_hot"]
    progress = _hot_progress(previous, changes(), [failure()], 30)
    assert progress["entered"] == 10
    hot = registration(changes(), [failure()], 0, previous=progress, now=31)
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET organize_result=organize_result||%s, lease_token=NULL, "
            "lease_until=NULL WHERE episode_id=%s",
            (json_value({"s4_hot": hot}), "first"),
        )
    assert _take(db).episode_id == "first"
    assert _take(db) is None
