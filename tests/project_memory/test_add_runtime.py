import os
import threading
import time

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock, call
from uuid import uuid4

import pytest

from memos.project_memory.add_dispatch import label_for
from memos.project_memory.add_runtime import EpisodeAddRuntime, RuntimeSettings
from memos.project_memory.add_store import PostgresAddStore
from memos.project_memory.judge import Answer, ModelError
from memos.project_memory.store import Scope
from tests.project_memory import test_committed_retrieval


retrieval_setup = test_committed_retrieval.setup


@pytest.fixture
def store():
    dsn = os.getenv("PG_TEST_DSN")
    if not dsn:
        pytest.skip("PG_TEST_DSN is required")
    db = PostgresAddStore(
        {"dsn": dsn, "schema_name": f"add_pipeline_{uuid4().hex}", "embedding_dimension": 3},
    )
    with db.transaction() as cur:
        cur.execute("INSERT INTO spaces (id, space_name, project_id) VALUES ('test','T','project')")
        cur.execute(
            "INSERT INTO domains (id, space_id, domain) VALUES ('product','test','product')"
        )
    yield db
    with db.transaction() as cur:
        from psycopg2 import sql

        cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(db.schema_name)))
    db.close()


def test_raw_messages_are_durable_if_queue_submission_fails(store):
    queue = Mock(side_effect=ConnectionError("unavailable"))
    runtime = EpisodeAddRuntime(store, Mock(), queue, Mock(), RuntimeSettings())
    request = SimpleNamespace(
        project_id="project",
        user_id="member",
        space_ids=["test"],
        messages=[{"role": "user", "content": "We use the new API."}],
    )

    accepted = runtime.accept(request)

    assert accepted["status"] == "running"
    assert runtime.status(accepted["task_id"], "other") is None
    assert runtime.status(accepted["task_id"], "member")["status"] == "in_progress"
    due = runtime.dispatch.due(runtime.now(), stale_seconds=60)
    assert len(due) == 1 and label_for(due[0]) == "project_add_process"
    assert store.load_episode(due[0]["id"])["messages"][0]["content"] == "We use the new API."


def test_recover_merge_handoff_and_lost_commit_reply(store, monkeypatch):
    from redis import Redis

    from memos.project_memory import add_runtime

    redis_url = os.getenv("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("REDIS_TEST_URL is required")
    client = Redis.from_url(redis_url)
    hub = Mock()
    work = []
    lost = {"project_add_merge_result", "commit_reply"}

    def submit(batch):
        if batch[0].label in lost:
            lost.remove(batch[0].label)
            raise ConnectionError("injected publish interruption")
        work.extend(batch)

    quote = "We decided to run daily checks."

    def write(scope, _prompt, inputs):
        if scope == "episode.extract":
            return {
                "episode_summary": "Daily checks",
                "drafts": [
                    {"kind": "decision", "message_id": "user-1", "quote": quote, "content": quote}
                ],
            }
        if scope == "episode.formation":
            return {
                "clusters": [
                    {
                        "episode_ids": [inputs["episodes"][0]["id"]],
                        "domain": "product",
                        "name": "Daily checks",
                        "independently_deliverable": True,
                        "affects_existing_decisions": False,
                    }
                ]
            }
        if scope == "episode.metadata":
            return {"summary": "Daily checks", "description": quote}
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write
    runtime = EpisodeAddRuntime(store, hub, submit, client, RuntimeSettings(formation_count=1))
    task = runtime.accept(
        SimpleNamespace(
            project_id="project",
            user_id="member",
            space_ids=["test"],
            messages=[{"message_id": "user-1", "role": "user", "content": quote}],
        )
    )
    commit = add_runtime.commit_changeset

    def commit_with_lost_reply(*args, **kwargs):
        result = commit(*args, **kwargs)
        if "commit_reply" in lost:
            lost.remove("commit_reply")
            raise ConnectionError("injected commit reply interruption")
        return result

    monkeypatch.setattr(add_runtime, "commit_changeset", commit_with_lost_reply)

    seen = []
    while work:
        message = work.pop(0)
        seen.append(message)
        runtime.handle([message])
    assert [message.label for message in seen] == [
        "project_add_process",
        "project_add_space",
        "project_add_merge",
    ]
    assert runtime.status(task["task_id"], "member")["status"] == "in_progress"

    # A different worker can publish and apply the same durable prepared ChangeSet.
    worker = EpisodeAddRuntime(store, hub, submit, client)
    worker.recover()
    assert len(work) == 1
    worker.handle(work + seen)
    assert not lost
    status = worker.status(task["task_id"], "member")
    assert status["status"] == "completed"
    topics = store.read_topics("test")
    assert len(topics) == 1
    assert status["memory_views"]["project"]["memory_ids"] == [topics[0]["id"]]
    assert len(topics[0]["decisions"]) == 1


def test_formation_reuses_committed_topic_for_another_staged_domain(store, monkeypatch):
    from redis import Redis

    redis_url = os.getenv("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("REDIS_TEST_URL is required")
    client = Redis.from_url(redis_url)
    with store.transaction() as cur:
        cur.execute(
            "INSERT INTO domains (id, space_id, domain) VALUES ('reliability','test','reliability')"
        )

    hub = Mock()
    work = []
    original = "We set the connection pool size to 8."
    conflict = "I recommend the connection pool size be 16."

    def write(scope, _prompt, inputs):
        if scope == "episode.extract":
            (message,) = inputs["episode"]
            return {
                "episode_summary": message["content"],
                "drafts": [
                    {
                        "kind": "decision",
                        "message_id": message["id"],
                        "quote": message["content"],
                        "content": message["content"],
                    }
                ],
            }
        if scope == "episode.assign":
            return {"action": "stage"}
        if scope == "episode.assign.batch":
            (row,) = inputs["episodes"]
            (target,) = row["candidates"]
            return {
                "assignments": [
                    {
                        "episode_id": row["episode_id"],
                        "action": "attach",
                        "topic_id": target["id"],
                        "relationship": "same_work",
                        "same_deliverable": True,
                        "positive_basis": "same_goal",
                        "independently_deliverable": False,
                        "affects_existing_decisions": True,
                    }
                ]
            }
        if scope == "episode.formation":
            target = next(iter(inputs["existing_topics"]), None)
            assignment = (
                {"topic_id": target["id"], "same_deliverable": True}
                if target
                else {
                    "domain": "reliability",
                    "name": "Connection pool",
                    "independently_deliverable": True,
                    "affects_existing_decisions": False,
                }
            )
            return {
                "clusters": [
                    {"episode_ids": [ep["id"]], **assignment}
                    for ep in inputs["episodes"]
                    if ep["domains"] == ["reliability"]
                ]
            }
        if scope == "dec.update":
            (target,) = inputs["decisions"]
            return {
                "results": [
                    {"n": 1, "decision_id": target["id"], "same_as": None, "action": "rewrite"}
                ]
            }
        if scope == "episode.metadata":
            return {"summary": "Connection pool size", "description": "Connection pool size"}
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write
    seed = EpisodeAddRuntime(store, hub, work.extend, client, RuntimeSettings(formation_count=1))
    runtime = EpisodeAddRuntime(store, hub, work.extend, client, RuntimeSettings(formation_count=2))
    read_topics = Mock(wraps=store.read_topics)
    monkeypatch.setattr(store, "read_topics", read_topics)

    def add(worker, user, domain, content):
        task = worker.accept(
            SimpleNamespace(
                project_id="project",
                user_id=user,
                space_ids=["test"],
                domains=[domain],
                messages=[{"message_id": user, "role": "user", "content": content}],
            )
        )
        while work:
            worker.handle([work.pop(0)])
        assert worker.status(task["task_id"], user)["status"] == "completed"

    with client:
        add(seed, "owner", "reliability", original)
        (topic_before,) = store.read_topics("test")
        read_topics.reset_mock()
        add(runtime, "member", "reliability", conflict)
        assert read_topics.call_args_list == [call("test", ["reliability"])]
        (old,) = store.read_staged("test")
        read_topics.reset_mock()
        add(runtime, "organizer", "product", "The release announcement is approved.")
        assert read_topics.call_args_list == [
            call("test", ["product"]),
            call("test", ["reliability"]),
        ]

    topics = store.read_topics("test")
    assert len(topics) == 1
    (topic_after,) = topics
    assert topic_after["id"] == topic_before["id"]
    from memos.project_memory.add_commit import entry_version

    assert entry_version(topic_after) == entry_version(topic_before) + 1
    (decision,) = topic_after["decisions"]
    assert decision["id"] == topic_before["decisions"][0]["id"]
    assert decision["content"] == original
    (alternative,) = decision["conflicts"]
    assert alternative["content"] == conflict
    assert alternative["user_ids"] == ["member"]
    moved = store.load_episode(old["id"])
    assert moved["staged_status"] == "moved"
    assert moved["moved_to_topic_id"] == topic_before["id"]


def test_episode_lifecycle_events_carry_stage_usage(store):
    from memos.llms.usage import CHAT, record_usage

    queue = []
    hub = Mock()

    def write(scope, _prompt, _inputs):
        record_usage(CHAT, "chat-m", {"prompt_tokens": 40, "completion_tokens": 2})
        return {"episode_summary": "", "drafts": []}

    hub.write.side_effect = write
    runtime = EpisodeAddRuntime(store, hub, queue.extend, Mock(), RuntimeSettings())
    runtime.accept(
        SimpleNamespace(
            user_id="member",
            space_ids=["test"],
            messages=[{"role": "user", "content": "We decided to keep weekly reviews."}],
        )
    )
    runtime.handle([queue.pop()])

    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT event, stage, detail FROM add_episode_events ORDER BY at, id")
        events = cur.fetchall()
    assert [row["event"] for row in events] == [
        "opened",
        "turn",
        "closed",
        "published",
        "claimed",
        "finished",
        "stage_done",
    ]
    assert events[1]["detail"]["chars"] == len("We decided to keep weekly reviews.")
    assert events[2]["detail"] == {"reason": "no_conversation"}
    assert events[3]["detail"] == {"label": "project_add_process"}
    done = events[-1]["detail"]
    assert done["next_stage"] == "done" and done["outcome"] == "skipped"
    assert done["usage"][0]["total_tokens"] == 42
    assert events[-2]["detail"]["outcome"] == "skipped"


def _staging_hub(formation_ids=None, *, cluster=True, formation_error=False, domain="product"):
    """A hub that stages every Episode and clusters all of them when asked."""
    hub = Mock()

    def write(scope, _prompt, inputs):
        if scope == "episode.extract":
            (message,) = inputs["episode"]
            return {
                "episode_summary": "connection pool sizing " + message["content"],
                "drafts": [
                    {
                        "kind": "decision",
                        "message_id": message["id"],
                        "quote": message["content"],
                        "content": message["content"],
                    }
                ],
            }
        if scope in {"episode.assign", "episode.assign.batch"}:
            rows = inputs.get("episodes")
            if rows is None:
                return {"action": "stage"}
            return {
                "assignments": [{"episode_id": r["episode_id"], "action": "stage"} for r in rows]
            }
        if scope == "episode.formation":
            if formation_error:
                raise ModelError("Formation down")
            if not cluster:
                return {"clusters": []}
            ids = [ep["id"] for ep in inputs["episodes"]]
            return {
                "clusters": [
                    {
                        "episode_ids": ids,
                        "domain": domain,
                        "name": "Connection pool sizing",
                        "independently_deliverable": True,
                        "affects_existing_decisions": False,
                    }
                ]
            }
        if scope == "dec.update":
            return {
                "results": [
                    {"n": row["n"], "decision_id": None, "same_as": None, "action": "add"}
                    for row in inputs["new"]
                ]
            }
        if scope == "episode.metadata":
            return {"summary": "Connection pool", "description": "Connection pool sizing"}
        raise AssertionError(f"Unexpected model operation {scope}")

    hub.write.side_effect = write
    return hub


def _add(runtime, work, user, content):
    runtime.accept(
        SimpleNamespace(
            user_id=user,
            conversation_id=f"conv-{user}",
            space_ids=["test"],
            domains=["product"],
            messages=[{"message_id": user, "role": "user", "content": content}],
        )
    )
    while work:
        runtime.handle([work.pop(0)])


def test_flush_closes_open_episodes_and_forms_the_tail_batch(store):
    from redis import Redis

    redis_url = os.getenv("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("REDIS_TEST_URL is required")
    work = []
    runtime = EpisodeAddRuntime(
        store, _staging_hub(), work.extend, Redis.from_url(redis_url), RuntimeSettings()
    )
    _add(runtime, work, "alice", "Pool size is 8 connections.")
    _add(runtime, work, "bob", "Keep the pool at 8 connections per worker.")

    first = runtime.flush("test")
    assert len(first["closed_episode_ids"]) == 2
    assert first["formation"]["reason"] == "EPISODES_IN_FLIGHT"
    while work:
        runtime.handle([work.pop(0)])
    assert len(store.read_staged("test")) == 2

    second = runtime.flush("test")
    assert second["pending_episode_ids"] == []
    formation = second["formation"]
    assert formation["ran"] is True and formation["formation_version"] == 1
    (topic,) = store.read_topics("test")
    assert formation["created_topic_ids"] == [topic["id"]]
    assert sorted(formation["moved"].values()) == [topic["id"], topic["id"]]
    assert store.read_staged("test") == []
    assert len(topic["decisions"]) >= 1
    assert second["staged_remaining"] == 0
    assert runtime.flush("test")["formation"]["reason"] == "NO_STAGED"


def test_quiet_space_forms_staged_episodes_only_after_the_interval(store):
    from datetime import timedelta

    from redis import Redis

    redis_url = os.getenv("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("REDIS_TEST_URL is required")
    work = []
    runtime = EpisodeAddRuntime(
        store,
        _staging_hub(),
        work.extend,
        Redis.from_url(redis_url),
        RuntimeSettings(formation_interval=3600),
    )
    _add(runtime, work, "alice", "Pool size is 8 connections.")
    _add(runtime, work, "bob", "Keep the pool at 8 connections per worker.")
    runtime.acceptance.close_open("test")
    for episode in runtime.dispatch.due(runtime.now(), stale_seconds=0):
        runtime._publish(episode["id"])
    while work:
        runtime.handle([work.pop(0)])
    assert len(store.read_staged("test")) == 2

    assert runtime.form_due_spaces() == []
    assert runtime.form_space("test")["reason"] == "NOT_DUE"
    later = runtime.now() + timedelta(hours=2)
    runtime.now = lambda: later
    (formed,) = runtime.form_due_spaces()
    assert formed["ran"] is True
    assert store.read_staged("test") == []


def _settled_runtime(store, hub, **settings):
    from redis import Redis

    redis_url = os.getenv("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("REDIS_TEST_URL is required")
    client = Redis.from_url(redis_url)
    client.delete(*client.keys("project_formation_*") or ["none"])
    work = []
    runtime = EpisodeAddRuntime(store, hub, work.extend, client, RuntimeSettings(**settings))
    _add(runtime, work, "alice", "Pool size is 8 connections.")
    _add(runtime, work, "bob", "Keep the pool at 8 connections per worker.")
    runtime.flush("test")
    while work:
        runtime.handle([work.pop(0)])
    return runtime, client


def test_forced_flush_does_not_age_unclustered_episodes(store):
    runtime, _ = _settled_runtime(store, _staging_hub(cluster=False))
    for _ in range(4):
        result = runtime.flush("test")
        assert result["formation"]["ran"] is True
    staged = store.read_staged("test")
    assert len(staged) == 2 and {ep["staged_attempts"] for ep in staged} == {0}
    assert result["staged_remaining"] == 2


def test_failed_quiet_formation_backs_off_but_flush_still_runs(store):
    from datetime import timedelta

    runtime, client = _settled_runtime(
        store, _staging_hub(formation_error=True), formation_interval=3600
    )
    later = runtime.now() + timedelta(hours=2)
    runtime.now = lambda: later
    assert runtime.form_due_spaces() == []
    assert client.exists(runtime._formation_key("backoff", "test"))
    assert runtime.form_space("test")["reason"] == "BACKING_OFF"
    assert runtime.flush("test")["formation"]["reason"] == "FORMATION_MODEL_UNAVAILABLE"


def test_concurrent_formation_planning_is_skipped(store):
    runtime, client = _settled_runtime(store, _staging_hub())
    client.set(runtime._formation_key("planning", "test"), "other", ex=60)
    try:
        assert runtime.flush("test")["formation"]["reason"] == "FORMATION_RUNNING"
    finally:
        client.delete(runtime._formation_key("planning", "test"))
    assert runtime.flush("test")["formation"]["ran"] is True


def _drain(runtime, work):
    while work:
        runtime.handle([work.pop(0)])


def _conversation(runtime, task_id, *texts):
    return runtime.accept(
        SimpleNamespace(
            task_id=task_id,
            user_id="member",
            conversation_id="chat",
            space_ids=["test"],
            messages=[
                {"message_id": f"{task_id}:{i}", "role": "user", "content": text}
                for i, text in enumerate(texts)
            ],
        )
    )


def _close_and_publish(runtime):
    closed = runtime.acceptance.close_open("test")
    for episode_id in closed:
        runtime._publish(episode_id)
    return closed


def test_a_work_switch_closes_the_episode_at_acceptance(store):
    calls = []

    def judge(scope, state, questions):
        calls.append(scope)
        if scope == "episode.switch":
            assert state["turns"][1]["member"] == "Now docs."
            assert state["turns"][1]["before"]["member"] == "Fix the export."
            return {q: Answer(q, "yes") for q in questions}
        return {q: Answer(q, "no") for q in questions}

    def write(scope, _prompt, inputs):
        calls.append(scope)
        return {"episode_summary": "", "drafts": []}

    hub = Mock()
    hub.write.side_effect = write
    hub.judge.side_effect = judge
    work = []
    runtime = EpisodeAddRuntime(store, hub, work.extend, Mock(), RuntimeSettings())
    task = _conversation(runtime, "task", "Fix the export.", "Now docs.")["task_id"]
    # The switch closed the first Episode before the second Turn was appended, so both are
    # processed at once instead of after the idle timeout.
    with store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT id FROM episodes ORDER BY message_seq_start")
        first_id, second_id = [row["id"] for row in cursor.fetchall()]
    assert store.load_episode(first_id)["close_reason"] == "work_switch"
    assert store.load_episode(first_id)["stage"] != "episode_open"
    assert calls == ["episode.switch"]
    _drain(runtime, work)
    # The first Episode is processed at once; the second is still open until it closes.
    assert calls == ["episode.switch", "episode.extract"]
    assert store.load_episode(second_id)["stage"] == "episode_open"
    (tail,) = _close_and_publish(runtime)
    assert tail == second_id
    _drain(runtime, work)
    # Extraction asks no boundary question of its own: the second Episode was opened by a
    # switch, so it keeps no previous-Episode basis.
    assert calls == ["episode.switch", "episode.extract", "episode.extract"]

    first = store.load_episode(first_id)
    assert (first["message_seq_start"], first["message_seq_end"]) == (1, 1)
    second = store.load_episode(second_id)
    assert (second["message_seq_start"], second["message_seq_end"]) == (2, 2)
    assert second["previous_episode_id"] == first_id
    assert second["boundary"]["continues_previous"] is False
    assert second["boundary"]["judged"] is False
    assert second["boundary"].get("switch") is True
    assert second["task_ranges"] == {"task": [2, 2]}
    assert first["task_ranges"] == {"task": [1, 1]}
    assert {first["outcome"], second["outcome"]} == {"skipped"}
    assert runtime.status(task, "member")["status"] == "completed"


def test_boundary_model_outage_falls_back_after_the_retries(store):
    def write(scope, _prompt, _inputs):
        return {"episode_summary": "", "drafts": []}

    hub = Mock()
    hub.write.side_effect = write
    hub.judge.side_effect = ModelError("boundary down")
    work = []
    clock = [datetime.now(timezone.utc)]
    runtime = EpisodeAddRuntime(
        store, hub, work.extend, Mock(), RuntimeSettings(), clock=lambda: clock[0]
    )
    _conversation(runtime, "one", "First work.")
    _close_and_publish(runtime)
    _drain(runtime, work)
    # The second Episode has a previous one, so extraction asks whether it continues it. An
    # outage keeps it together with continuity assumed instead of failing the Episode; the
    # switch judgment at acceptance already fell back the same way.
    _conversation(runtime, "two", "Second part.")
    (closed,) = _close_and_publish(runtime)
    for _ in range(4):
        _drain(runtime, work)
        clock[0] += timedelta(seconds=60)
        runtime.recover()
    episode = store.load_episode(closed)
    assert episode["outcome"] == "skipped"
    assert episode["warnings"] == ["BOUNDARY_MODEL_UNAVAILABLE"]
    assert episode["boundary"] == {
        "starts": [0],
        "continues_previous": True,
        "judged": False,
        "reasons": [],
    }


def test_a_switch_drops_the_previous_topic_from_recall(store, monkeypatch):
    from memos.project_memory import add_runtime

    seen = []

    def recall(episode, topics, ranked=None, **kwargs):
        seen.append(episode.get("previous"))
        return []

    monkeypatch.setattr(add_runtime, "recall_candidates", recall)
    switch = {"continues": "no"}

    def judge(scope, state, questions):
        return {q: Answer(q, switch.get(q, "no")) for q in questions}

    def write(scope, _prompt, inputs):
        (message,) = inputs["episode"]
        quote = message["content"]
        draft = {"kind": "decision", "message_id": message["id"], "quote": quote, "content": quote}
        return {"episode_summary": quote, "drafts": [draft]}

    hub = Mock()
    hub.write.side_effect = write
    hub.judge.side_effect = judge
    work = []
    runtime = EpisodeAddRuntime(store, hub, work.extend, Mock(), RuntimeSettings())
    for task, text in (("one", "We use the old API."), ("two", "We ship on Friday.")):
        _conversation(runtime, task, text)
        _close_and_publish(runtime)
        _drain(runtime, work)
    switch["continues"] = "yes"
    _conversation(runtime, "three", "We keep shipping on Friday.")
    _close_and_publish(runtime)
    _drain(runtime, work)
    # First Episode: nothing before it; second: a switch; third: continues the second.
    assert seen[0] is None and seen[1] is None
    assert seen[2]["outcome"] == "staged"


def test_dropped_drafts_are_kept_with_the_episode(store):
    def judge(_scope, _prompt, _inputs):
        return {"answers": {"continues": {"noul": "no"}}}

    def write(_scope, _prompt, _inputs):
        # The quote is not in the message, so this draft cannot be kept.
        return {
            "episode_summary": "导出",
            "drafts": [
                {"kind": "decision", "content": "导出 csv", "message_id": "x", "quote": "?"}
            ],
        }

    hub = Mock()
    hub.write.side_effect = write
    hub.judge.side_effect = judge
    work = []
    runtime = EpisodeAddRuntime(store, hub, work.extend, Mock(), RuntimeSettings())
    _conversation(runtime, "task", "Export prices.")
    (closed,) = _close_and_publish(runtime)
    _drain(runtime, work)
    episode = store.load_episode(closed)
    assert episode["outcome"] == "skipped"
    assert "DRAFT_MESSAGE_NOT_IN_EPISODE" in episode["warnings"]
    assert episode["draft_notes"][0]["reason"] == "message_not_in_episode"


@pytest.mark.parametrize("metadata_first", [True, False], ids=["metadata-first", "entries-first"])
def test_stage3_metadata_and_stage4_entries_publish_independently(
    retrieval_setup, monkeypatch, metadata_first
):
    from redis import Redis

    from memos.project_memory import add_runtime

    redis_url = os.getenv("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("REDIS_TEST_URL is required")
    store, _, retrieval, tenant, space, _ = retrieval_setup
    scope = Scope(tenant, (space,), ("开发",))
    entry_text = "Limit perworker connections to eight."
    summary = "Connection pool allocation"
    description = "Worker pool sizing policy."
    entered = threading.Event()
    release = threading.Event()
    published = threading.Event()
    hub = _staging_hub(domain="开发")
    write = hub.write.side_effect

    def gated_write(scope, prompt, inputs):
        if scope == "episode.metadata":
            from memos.llms.usage import CHAT, record_usage

            if not metadata_first:
                entered.set()
                assert release.wait(10)
            record_usage(CHAT, "metadata-test", {"prompt_tokens": 17, "completion_tokens": 5})
            return {"summary": summary, "description": description}
        return write(scope, prompt, inputs)

    queued = Queue()

    def submit(batch):
        for message in batch:
            queued.put(message)
        if batch[0].label == "project_add_merge":
            published.set()

    hub.write.side_effect = gated_write
    original_merge = add_runtime.prepare_merge

    def gated_merge(model, plan):
        if metadata_first and plan["assignments"]:
            entered.set()
            assert release.wait(10)
        return original_merge(model, plan)

    monkeypatch.setattr(add_runtime, "prepare_merge", gated_merge)
    runtime = EpisodeAddRuntime(
        store, hub, submit, Redis.from_url(redis_url), RuntimeSettings(formation_count=1)
    )

    def search(keyword):
        hits, _ = retrieval.recall(scope, "project", keyword, None, None, 5, threshold=0)
        return [hit.data for hit in hits]

    def wait_for_summary(topic_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            public = retrieval.get(scope, topic_id, metadata_only=False)
            if public and public["topic_summary"] == summary:
                return
            time.sleep(0.02)
        pytest.fail("Get did not expose the Stage3 summary")

    def assert_visible(topic_id, *, has_metadata, has_entry):
        topic = retrieval.get(scope, topic_id, metadata_only=False)
        assert topic["id"] == topic_id and topic["space_id"] == space
        assert topic["topic_summary"] == (summary if has_metadata else "")
        assert topic["topic_description"] == (description if has_metadata else "")
        assert [decision["content"] for decision in topic["decisions"]] == (
            [entry_text] if has_entry else []
        )
        by_summary = search("allocation")
        assert [hit["id"] for hit in by_summary] == ([topic_id] if has_metadata else [])
        if by_summary:
            assert by_summary[0]["topic_summary"] == summary
        by_entry = search("perworker")
        assert [hit["id"] for hit in by_entry] == ([topic_id] if has_entry else [])
        if by_entry:
            (decision,) = by_entry[0]["decisions"]
            assert decision["content"] == entry_text
            assert retrieval.get(scope, decision["id"], metadata_only=False)["topic_id"] == topic_id

    with ThreadPoolExecutor(max_workers=1) as worker:
        try:
            task = runtime.accept(
                SimpleNamespace(
                    user_id="alice",
                    project_id=tenant,
                    space_ids=[space],
                    domains=["开发"],
                    messages=[{"message_id": "m", "role": "user", "content": entry_text}],
                )
            )
            runtime.handle([queued.get(timeout=5)])
            organizing = worker.submit(runtime.handle, [queued.get(timeout=5)])
            assert published.wait(5), "Stage3 waited for metadata before handing off Stage4"
            organizing.result(timeout=5)
            (shell,) = search("sizing")
            topic_id = shell["id"]
            merging = worker.submit(runtime.handle, [queued.get(timeout=5)])
            assert entered.wait(5)
            if metadata_first:
                wait_for_summary(topic_id)
                assert_visible(topic_id, has_metadata=True, has_entry=False)
                assert runtime.status(task["task_id"], "alice")["status"] == "in_progress"
                release.set()
            merging.result(timeout=5)
            runtime.handle([queued.get(timeout=5)])
            assert runtime.status(task["task_id"], "alice")["status"] == "completed"
            if not metadata_first:
                assert_visible(topic_id, has_metadata=False, has_entry=True)
                metrics = runtime.status(task["task_id"], "alice")["memory_views"]["project"][
                    "metrics"
                ]
                assert metrics["usage"]["complete"] is False
                release.set()
            wait_for_summary(topic_id)
            assert_visible(topic_id, has_metadata=True, has_entry=True)
            metrics = runtime.status(task["task_id"], "alice")["memory_views"]["project"]["metrics"]
            assert metrics["usage"]["total_tokens"] == 22
        finally:
            release.set()
            runtime.stop()


def test_quiet_scan_resumes_attached_formation_without_regrouping(store, monkeypatch):
    from memos.project_memory import add_runtime

    hub = _staging_hub()
    runtime, _ = _settled_runtime(store, hub)
    original_merge = add_runtime.prepare_merge

    def interrupt(_hub, _plan):
        raise ConnectionError("worker stopped after durable Topic assignment")

    try:
        with monkeypatch.context() as patch:
            patch.setattr(add_runtime, "prepare_merge", interrupt)
            with pytest.raises(ConnectionError):
                runtime.flush("test")
        assert store.staged_count("test") == 0
        assert store.read_topics("test")[0]["decisions"] == []
        assert add_runtime.prepare_merge is original_merge

        (result,) = runtime.form_due_spaces()

        assert result["ran"] and result["created_topic_ids"] == [store.read_topics("test")[0]["id"]]
        assert len(store.read_topics("test")[0]["decisions"]) == 2
        assert [call.args[0] for call in hub.write.call_args_list].count("episode.formation") == 1
        assert runtime.flush("test")["formation"]["reason"] == "NO_STAGED"
    finally:
        runtime.stop()


@pytest.mark.parametrize("failure", ["lost-handoff", "entry-conflict"])
def test_attached_episode_retries_on_its_original_topic(store, monkeypatch, failure):
    from redis import Redis

    redis_url = os.getenv("REDIS_TEST_URL")
    if not redis_url:
        pytest.skip("REDIS_TEST_URL is required")
    work = []
    hub = _staging_hub()
    runtime = EpisodeAddRuntime(
        store, hub, work.extend, Redis.from_url(redis_url), RuntimeSettings(formation_count=1)
    )
    task = runtime.accept(
        SimpleNamespace(
            user_id="alice",
            space_ids=["test"],
            domains=["product"],
            messages=[{"message_id": "m", "role": "user", "content": "Pool size is 8."}],
        )
    )
    try:
        runtime.handle([work.pop(0)])
        if failure == "lost-handoff":
            with monkeypatch.context() as patch:
                patch.setattr(
                    runtime, "_advance", Mock(side_effect=ConnectionError("handoff lost"))
                )
                runtime.handle([work.pop(0)])
            assert work == []
            real_now = runtime.now
            runtime.now = lambda: real_now() + timedelta(seconds=3)
            runtime.recover()
        else:
            runtime.handle([work.pop(0)])
            runtime.handle([work.pop(0)])
            assert work[0].label == "project_add_merge_result"
            # A concurrent Entry commit invalidates this prepared change set.
            with store.transaction() as cur:
                cur.execute("UPDATE topics SET version = version + 1 WHERE space_id = 'test'")
            runtime.handle([work.pop(0)])
            assert work[0].label == "project_add_merge"
        (attached,) = store.read_topics("test")

        _drain(runtime, work)

        status = runtime.status(task["task_id"], "alice")
        assert status["status"] == "completed"
        assert status["memory_views"]["project"]["memory_ids"] == [attached["id"]]
        (committed,) = store.read_topics("test")
        assert committed["id"] == attached["id"] and len(committed["decisions"]) == 1
        assert [call.args[0] for call in hub.write.call_args_list].count("episode.formation") == 1
    finally:
        runtime.stop()


def _draft_writer(summary, message_id, quote):
    """An extraction that keeps one decision, so the Episode keeps its summary."""
    hub = Mock()
    hub.write.return_value = {
        "episode_summary": summary,
        "drafts": [
            {"kind": "decision", "message_id": message_id, "quote": quote, "content": quote}
        ],
    }
    return hub


def test_extraction_embeds_the_accepted_turn_and_the_episode_summary(store):
    """Acceptance stores the Turn skeleton without a vector; extraction fills it and the
    Episode summary's vector."""
    work = []
    hub = _draft_writer("run checks, all green", "q", "run checks")
    runtime = EpisodeAddRuntime(
        store, hub, work.extend, Mock(), embedder=lambda texts: [[1, 0, 0] for _ in texts]
    )
    runtime.accept(
        SimpleNamespace(
            user_id="member",
            space_ids=["test"],
            messages=[
                {"role": "user", "message_id": "q", "content": "run checks"},
                {
                    "role": "assistant",
                    "message_id": "c",
                    "content": "checking",
                    "tool_calls": [
                        {
                            "type": "function",
                            "id": "call",
                            "function": {"name": "check", "arguments": "{}"},
                        }
                    ],
                },
                {"role": "tool", "message_id": "t", "tool_call_id": "call", "content": "verbose"},
                {"role": "assistant", "message_id": "a", "content": "all green"},
            ],
        )
    )
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT embedding FROM turns")
        assert cur.fetchall() == [{"embedding": None}]
    runtime.handle([work.pop()])
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT turn_id, message_ids, content, embedding::text FROM turns")
        (turn,) = cur.fetchall()
        assert turn["turn_id"] == "q" and turn["message_ids"] == ["q", "c", "t", "a"]
        assert turn["content"] == "成员：run checks\nAgent：all green\n工具：check"
        assert turn["embedding"] == "[1,0,0]"
        cur.execute("SELECT episode_summary, embedding::text FROM episodes")
        assert cur.fetchall() == [
            {"episode_summary": "run checks, all green", "embedding": "[1,0,0]"}
        ]


def test_transient_embedding_failure_retries_the_summary_vector(store):
    """A provider failure leaves the Turn without a vector and retries the extraction; the
    retry fills both vectors and writes the summary once."""
    work = []
    hub = _draft_writer("verify release", "v", "verify release")
    down = ConnectionError("provider unavailable")
    embed = Mock(side_effect=[down, down, [[1, 0, 0]], [[0, 1, 0]]])
    clock = [datetime.now(timezone.utc)]
    runtime = EpisodeAddRuntime(
        store, hub, work.extend, Mock(), clock=lambda: clock[0], embedder=embed
    )
    runtime.accept(
        SimpleNamespace(
            user_id="member",
            space_ids=["test"],
            messages=[
                {"role": "user", "message_id": "v", "content": "verify release"},
                {"role": "assistant", "message_id": "r", "content": "release verified"},
            ],
        )
    )
    runtime.handle([work.pop()])
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT content, embedding FROM turns")
        assert cur.fetchall() == [
            {"content": "成员：verify release\nAgent：release verified", "embedding": None}
        ]
        cur.execute("SELECT episode_summary,embedding FROM episodes")
        assert cur.fetchone() == {"episode_summary": None, "embedding": None}
    clock[0] += timedelta(seconds=5)
    runtime.recover()
    runtime.handle([work.pop()])
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT embedding::text FROM turns")
        assert [row["embedding"] for row in cur] == ["[1,0,0]"]
        cur.execute("SELECT episode_summary,embedding::text FROM episodes")
        assert cur.fetchone() == {"episode_summary": "verify release", "embedding": "[0,1,0]"}
