"""Publication boundaries observed from a second PostgreSQL connection."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic, sleep

import pytest

from memos.project_memory import add_merge
from memos.project_memory.add_attachment import pending_formation_plans
from memos.project_memory.store import RetrievalStore, Scope
from tests.project_memory import test_add_entries as entries
from tests.project_memory.helpers import drain
from tests.project_memory.test_add_runtime import _runtime
from tests.project_memory.test_add_topics import _add


add_store = entries.add_store
space = entries.space


def _staged(store, db):
    runtime = _runtime(store, db, entries._lane_hub(), formation_count=1)
    eid = _add(runtime.acceptance, "t1", "Pool size is 8 connections.")
    drain(db, runtime.steps)
    return runtime, eid


def _wait_for_topic(store, ready):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        topics = store.read_topics("s")
        if topics and ready(topics[0]):
            return topics[0]
        sleep(0.02)
    pytest.fail("Independent S4 publication did not complete")


def _ids(runtime):
    return runtime.status("t1", "member")["memory_views"]["project"]["memory_ids"]


def test_slow_then_invalid_overview_hides_persisted_entries(add_store, project_db, space):
    runtime, eid = _staged(add_store, project_db)
    write = runtime.hub.write.side_effect
    release = Event()

    def invalid(scope, prompt, inputs):
        if scope == "episode.metadata":
            assert release.wait(15)
            return {}
        return write(scope, prompt, inputs)

    runtime.hub.write.side_effect = invalid
    reader = RetrievalStore(project_db)
    scope = Scope(None, (space,))
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(runtime.form_space, space)
        try:
            topic = _wait_for_topic(add_store, lambda t: t["decisions"])
            assert not topic["committed_at"]
            assert not _ids(runtime)
            assert not reader.list_topics(scope, 1, 10, {})["total"]
            assert not reader.get(scope, topic["id"])
            # The original staged decision remains readable without a public Topic.
            staged = reader.get(scope, topic["decisions"][0]["id"])
            assert not staged or not staged["topic_ids"]
            hits, _ = reader.recall(scope, "pool", None, None, 10, 0)
            assert topic["id"] not in {hit.data["id"] for hit in hits}
        finally:
            release.set()
        assert future.result(timeout=10)["reason"] == "MODEL_CALL_FAILED"
    assert not reader.get(scope, topic["id"])
    assert not _ids(runtime)
    runtime.hub.write.side_effect = write
    assert runtime.form_space(space, force=True)["ran"]
    assert _ids(runtime) == [topic["id"]]
    assert add_store.load_episode(eid)["outcome"] == "committed"
    (published,) = add_store.read_topics(space)
    assert (
        published["topic_description"]
        == "**Current approach**\nUse a shared pool.\n\n**Latest progress**\n- Connection pool sizing"
    )
    assert [d["id"] for d in published["decisions"]] == [topic["decisions"][0]["id"]]


def test_single_slow_failing_entry_does_not_delay_or_replay_overview(
    add_store, project_db, space, monkeypatch
):
    runtime, eid = _staged(add_store, project_db)
    release = Event()
    reader = RetrievalStore(project_db)
    scope = Scope(None, (space,))

    def fail(*args, **kwargs):
        assert release.wait(15)
        raise TimeoutError

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as pool:
        patch.setattr(add_merge, "plan_status", fail)
        future = pool.submit(runtime.form_space, space)
        try:
            topic = _wait_for_topic(add_store, lambda t: t["committed_at"])
            assert not topic["decisions"]
            assert topic["topic_summary"] == "Connection pool"
            assert (
                topic["topic_description"]
                == "**Current approach**\nUse a shared pool.\n\n**Latest progress**\n- Connection pool sizing"
            )
            assert reader.list_topics(scope, 1, 10, {})["total"] == 1
            assert reader.get(scope, topic["id"])
            hits, _ = reader.recall(scope, "pool", None, None, 10, 0)
            assert topic["id"] in {hit.data["id"] for hit in hits}
            assert _ids(runtime) == [topic["id"]]
        finally:
            release.set()
        assert future.result(timeout=10)["reason"] == "MODEL_CALL_FAILED"
    assert _ids(runtime) == [topic["id"]]
    assert reader.get(scope, topic["id"])
    (plan,) = pending_formation_plans(add_store, space)
    assert plan["assignments"][0]["overview_done"]
    assert add_store.load_episode(eid)["outcome"] == "staged"
    restarted = _runtime(add_store, project_db, entries._lane_hub(), formation_count=1)
    assert restarted.form_space(space, force=True)["ran"]
    assert not any(c.args[0] == "episode.metadata" for c in restarted.hub.write.call_args_list)
    assert _ids(runtime) == [topic["id"]]
    assert len(add_store.read_topics(space)[0]["decisions"]) == 1


def test_concurrent_s4_transactions_leave_room_for_a_reader(add_store, space):
    """Three entry types and a header may finish together on a four-connection pool."""
    from contextlib import ExitStack

    from memos.project_memory.entry_checkpoint import checkpoints

    started = Event()

    def publication():
        with checkpoints({}, lambda delta: None):
            started.set()
            return add_store.read_space(space)

    with ThreadPoolExecutor(1) as pool, add_store.transaction(readonly=True):
        # One client reads while the three entry transactions are in flight.
        with ExitStack() as stack, checkpoints({}, lambda delta: None):
            for _ in range(add_store.pool.maxconn - 1):
                stack.enter_context(add_store.transaction())
            future = pool.submit(publication)
            assert started.wait(5)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)
        assert future.result(timeout=5)


@pytest.mark.parametrize("missing_labels", [True, False])
def test_rewrite_publishes_only_labeled_status_and_excludes_plans(
    add_store, project_db, space, missing_labels
):
    runtime, _ = _staged(add_store, project_db)
    write = runtime.hub.write.side_effect
    first = (
        "**Current approach**\nUse a shared pool.\n\n**Latest progress**\n- "
        + "Connection pooling " * 45
    )
    first = first.strip() + "\n\n**后续计划**\n- Pat will roll out on Monday."
    if missing_labels:
        first = "Use a shared pool. Staging passed."
    final = "**Current approach**\nUse a shared pool.\n\n**Latest progress**\n- Staging passed.\n\n**后续计划**\n- Pat will roll out on Monday."
    calls = []

    def metadata(scope, prompt, inputs):
        if scope != "episode.metadata":
            return write(scope, prompt, inputs)
        if inputs.get("field") == "topic_summary":
            return {"summary": "Connection pool"}
        calls.append(inputs)
        return {"summary": "Connection pool", "description": first if len(calls) == 1 else final}

    runtime.hub.write.side_effect = metadata
    assert runtime.form_space(space)["ran"]
    assert len(calls) == 2
    if missing_labels:
        assert "approach_prefix" in calls[1]["validation_error"]
    else:
        assert calls[1]["previous_output"]["description"] == first.split("**后续计划**")[0].rstrip()
    (topic,) = add_store.read_topics(space)
    assert (
        topic["committed_at"]
        and topic["topic_description"] == final.split("**后续计划**")[0].rstrip()
    )
    assert len(topic["decisions"]) == 1
    assert _ids(runtime) == [topic["id"]]


def test_invalid_nonempty_overviews_publish_on_the_first_formation(add_store, project_db, space):
    from collections import Counter

    runtime, eid = _staged(add_store, project_db)
    write = runtime.hub.write.side_effect
    attempts = Counter()

    def invalid(scope, prompt, inputs):
        if scope != "episode.metadata":
            return write(scope, prompt, inputs)
        field = inputs["field"]
        attempts[field] += 1
        key = field.removeprefix("topic_")
        return {key: f"Pool settings.\nPass {attempts[field]}."}

    runtime.hub.write.side_effect = invalid
    assert runtime.form_space(space)["ran"]
    (topic,) = add_store.read_topics(space)
    assert attempts == {"topic_summary": 2, "topic_description": 2}
    assert topic["committed_at"]
    assert topic["topic_summary"] == topic["topic_description"] == "Pool settings.\nPass 2."
    assert _ids(runtime) == [topic["id"]]
    assert add_store.load_episode(eid)["outcome"] == "committed"
    assert not pending_formation_plans(add_store, space)


def test_original_task_tracks_published_topic_through_overview_exhaustion(
    add_store, project_db, space
):
    from tests.project_memory.helpers import task_status

    runtime, eid = _staged(add_store, project_db)
    write = runtime.hub.write.side_effect

    def invalid(scope, prompt, inputs):
        if scope == "episode.metadata":
            return {}  # No field text is available even after correction.
        return write(scope, prompt, inputs)

    def check(state, ids):
        for result in (runtime.status("t1", "member"), task_status(add_store, project_db, "t1")):
            assert result["status"] == state
            assert result["memory_views"]["updated"] == len(ids)
            project = result["memory_views"]["project"]
            assert project["memory_ids"] == ids
            if state == "failed":
                assert project["error"] == {"reason": "MODEL_CALL_FAILED"}
            else:
                assert not project.get("error")

    check("running", [])
    runtime.hub.write.side_effect = invalid
    assert runtime.form_space(space)["reason"] == "MODEL_CALL_FAILED"
    (topic,) = add_store.read_topics(space)
    tid = topic["id"]
    assert not topic["committed_at"]
    check("running", [])
    # Older workers could publish entries before the overview. Reproduce that
    # persisted state without exposing a reservation on current workers.
    with add_store.transaction() as cur:
        cur.execute(
            "UPDATE topics SET extra=extra || jsonb_build_object('committed_at', now()) WHERE id=%s",
            (tid,),
        )
    assert not add_store.load_episode(eid)["receipt_topic_ids"]
    check("running", [tid])
    for expected in ("running", "failed"):
        assert runtime.form_space(space)["reason"] == "MODEL_CALL_FAILED"
        check(expected, [tid])
        partial = add_store.load_episode(eid)
        assert partial["receipt_topic_ids"] == [tid]
        assert "formation_entry_receipt" not in partial["organize_result"]
    assert add_store.load_episode(eid)["stage"] == 5
    runtime.hub.write.side_effect = write
    assert runtime.form_space(space, force=True)["ran"]
    check("completed", [tid])
    assert add_store.load_episode(eid)["receipt_topic_ids"] == [tid]
    (recovered,) = add_store.read_topics(space)
    assert [d["id"] for d in recovered["decisions"]] == [d["id"] for d in topic["decisions"]]


@pytest.mark.parametrize("slow", ["topic_summary", "topic_description"])
@pytest.mark.parametrize("pause", ["model", "write"])
def test_same_topic_waits_through_field_write_but_other_field_and_entries_run(
    add_store, project_db, space, monkeypatch, pause, slow
):
    from datetime import timedelta

    from memos.project_memory import entry_publish
    from memos.project_memory.add_queue import Worker
    from tests.project_memory.test_s4_claim import _take

    hub = entries._lane_hub()
    ctx, ids, before = entries._two_attached(
        add_store, project_db, hub, "Raised the pool after timeouts.", "Lowered the idle timeout."
    )
    write = hub.write.side_effect
    publish = entry_publish._publish
    started, release = Event(), Event()
    values = {
        "topic_summary": ["Larger connection pool", "Shorter idle timeout"],
        "topic_description": [
            "**Current approach**\nUse a shared pool.\n\n**Latest progress**\n- Raised the pool after timeouts.",
            "**Current approach**\nUse a shared pool.\n\n**Latest progress**\n- Lowered the idle timeout.",
        ],
    }
    seen = {key: [] for key in values}
    fast = next(k for k in values if k != slow)

    def pause_head():
        started.set()
        assert release.wait(20)

    def observe(scope, prompt, inputs, *_):
        if scope != "episode.metadata":
            return write(scope, prompt, inputs)
        field = inputs.get("field", "topic_summary")
        key = field.removeprefix("topic_")
        seen[field].append(inputs["previous_" + key])
        if field == slow and len(seen[field]) == 1 and pause == "model":
            pause_head()
        return {key: values[field][len(seen[field]) - 1]}

    def publish_late(context, changes, job, run):
        if pause == "write" and changes.get("overview_field") == slow and job.episode_id == ids[0]:
            pause_head()
        return publish(context, changes, job, run)

    def run(job):
        worker = Worker(project_db, entries.EntryStep(project_db, ctx), 1, timedelta(seconds=90))
        worker.run_job(job)

    monkeypatch.setattr(entry_publish, "_publish", publish_late)
    hub.write.side_effect = observe
    with ThreadPoolExecutor(1) as pool:
        first = _take(project_db)
        assert first.episode_id == ids[0]
        future = pool.submit(run, first)
        try:
            assert started.wait(5)
            _wait_for_topic(add_store, lambda t: t[fast] == values[fast][0])
            second = _take(project_db)
            assert second.episode_id == ids[1]
            run(second)
            assert seen[slow] == [before[slow]]
            assert seen[fast] == [before[fast], values[fast][0]]
            waiting = add_store.load_episode(ids[1])
            assert waiting["stage"] == 4 and not waiting["attempt"]
            retry = waiting["organize_result"]["retry"]
            assert retry["reason"] == "OVERVIEW_QUEUE_WAIT" and not retry["other_attempts"]
            assert not retry["counts"]
            assignment = waiting["topic_plan"]["assignments"][0]
            assert assignment["overview_fields"] == [fast]
            assert all(d["committed"] for ep in assignment["episodes"] for d in ep["drafts"])
            assert all(_take(project_db) is None for _ in range(5))
        finally:
            release.set()
        future.result(timeout=10)
    run(_take(project_db))
    assert [add_store.load_episode(eid)["stage"] for eid in ids] == [5, 5]
    (topic,) = add_store.read_topics(space)
    for field in values:
        assert seen[field] == [before[field], values[field][0]]
        assert topic[field] == values[field][1]
    assert len(topic["timeline"]) == len(topic["experiences"]) == 2


@pytest.mark.parametrize("expired", [False, True])
def test_four_stale_headers_recover_unless_s4_is_already_two_hours_old(
    add_store, project_db, space, monkeypatch, expired
):
    from datetime import timedelta

    from memos.project_memory import entry_publish
    from memos.project_memory.add_queue import Worker
    from tests.project_memory.test_s4_claim import _take

    hub = entries._lane_hub()
    ctx, ids, topic = entries._two_attached(
        add_store, project_db, hub, "Lowered the idle timeout.", "Raised the pool."
    )
    with add_store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET next_retry_time=now()+interval '1 hour' WHERE episode_id=%s",
            (ids[1],),
        )
        if expired:
            cur.execute(
                """UPDATE add_jobs SET organize_result=jsonb_set(organize_result,
                '{topic_plan,s4_started_at}',to_jsonb(extract(epoch from now())-7201))
                WHERE episode_id=%s""",
                (ids[0],),
            )
    publish = entry_publish._publish
    attempts = []

    def race(context, changes, job, run):
        if (
            changes.get("overview_only")
            and changes.get("overview_field", "topic_summary") == "topic_summary"
            and len(attempts) < 4
        ):
            attempts.append(job.episode_id)
            with add_store.transaction() as cur:
                cur.execute(
                    "UPDATE topics SET topic_summary=%s WHERE id=%s",
                    (f"External edit {len(attempts)}", topic["id"]),
                )
        return publish(context, changes, job, run)

    monkeypatch.setattr(entry_publish, "_publish", race)
    for i in range(4 if expired else 5):
        with add_store.transaction() as cur:
            cur.execute("UPDATE add_jobs SET next_retry_time=NULL WHERE episode_id=%s", (ids[0],))
        job = _take(project_db)
        assert job.episode_id == ids[0]
        Worker(project_db, entries.EntryStep(project_db, ctx), 1, timedelta(seconds=90)).run_job(
            job
        )
        ep = add_store.load_episode(ids[0])
        if i < 3 or (not expired and i == 3):
            assert ep["stage"] == 4
            assert ep["organize_result"]["retry"]["reason"] == "SNAPSHOT_CHANGED"
            assert "SNAPSHOT_CHANGED" not in ep["organize_result"]["retry"]["other_attempts"]
    assert attempts == [ids[0]] * 4
    if expired:
        assert ep["stage"] == 6 and ep["error"]["attempt"] == 4
        assert ep["error"]["reason"] == "SNAPSHOT_CHANGED"
        assert ep["error"]["partial_result"]["commit_state"] == "partial"
    else:
        assert ep["stage"] == 5
    (current,) = add_store.read_topics(space)
    assert len(current["timeline"]) == len(current["experiences"]) == 1


def test_concurrent_fields_reproject_combined_text_without_repeating_llm(
    add_store, project_db, space, monkeypatch
):
    from threading import Barrier

    from memos.project_memory import entry_publish
    from memos.project_memory.add_index import projection_key

    runtime, _ = _staged(add_store, project_db)
    publish = entry_publish._publish
    both = Barrier(2)
    submitted = set()
    texts = []

    def race(context, changes, job, run):
        field = changes.get("overview_field")
        if field and field not in submitted:
            submitted.add(field)
            both.wait(timeout=8)
        return publish(context, changes, job, run)

    def embed(batch):
        texts.extend(batch)
        return [
            [0, 1, 0] if "\nConnection pool\n**Current approach**" in text else [1, 0, 0]
            for text in batch
        ]

    runtime.embedder = embed
    runtime.embedding_model_id = "test"
    monkeypatch.setattr(entry_publish, "_publish", race)
    assert runtime.form_space(space)["ran"]
    assert submitted == {"topic_summary", "topic_description"}
    assert sorted(
        c.args[2]["field"]
        for c in runtime.hub.write.call_args_list
        if c.args[0] == "episode.metadata"
    ) == sorted(submitted)
    (topic,) = add_store.read_topics(space)
    header = "\n".join(topic[k] for k in ("topic_name", "topic_summary", "topic_description"))
    assert texts.count(header) == 1
    assert topic["embedding"] == "[0,1,0]"
    assert topic["extra"]["topic_projection_key"] == projection_key(header, "test", 3)


@pytest.mark.parametrize("failed", ["topic_description", "topic_summary"])
def test_one_field_outage_does_not_spend_validation_retries_or_replay_its_sibling(
    add_store, project_db, space, failed
):
    from collections import Counter

    from memos.project_memory.judge import ModelRequestError

    runtime, eid = _staged(add_store, project_db)
    base = runtime.hub.write.side_effect
    attempts = Counter()
    other = "topic_summary" if failed == "topic_description" else "topic_description"

    def offline(scope, prompt, inputs):
        if scope == "episode.metadata":
            field = inputs["field"]
            attempts[field] += 1
            if failed == field and attempts[field] <= 8:
                raise ModelRequestError("unavailable")
        return base(scope, prompt, inputs)

    runtime.hub.write.side_effect = offline
    for _ in range(4):
        result = runtime.form_space(space, force=True)
        assert result["reason"] == "MODEL_CALL_FAILED" and not result["exhausted"]
        data = add_store.load_episode(eid)["organize_result"]
        assert data["formation_run"]["failures"] == 0
        assert data["formation_run"]["provider_deadline"]
        assert data["formation_plan"]["assignments"][0]["overview_fields"] == [other]
        assert not _ids(runtime)
    assert runtime.form_space(space, force=True)["ran"]
    assert attempts == {failed: 9, other: 1}
    assert _ids(runtime)
