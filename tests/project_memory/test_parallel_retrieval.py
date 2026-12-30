"""Concurrency and failure isolation of project search."""

import asyncio

from contextlib import closing, nullcontext
from datetime import datetime, timezone
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.api.product_models import ProjectExperienceHit
from memos.project_dbs.base import BaseProjectDB
from memos.project_dbs.exceptions import PoolCapacityError, QueryAbortedError
from memos.project_dbs.item import EntryHit, Experience, Topic
from memos.project_dbs.postgres_writer import _entry_values
from memos.project_memory.add_index import index_changeset, topic_item_content
from memos.project_memory.index import Vector
from memos.project_memory.retrieval import ProjectRetrieval
from memos.project_memory.store import RetrievalStore, RetrievalUnavailableError, Scope
from memos.project_memory.topic_projection import entry_snapshot


TEXT = ("topics", "entries", "message_rows", "episodes")
VECTOR = Vector(model="fixture", values=[1.0, 0.0, 0.0])
SCOPE = Scope("p", ("s",))


@pytest.fixture
def db():
    db = Mock(spec=BaseProjectDB)
    db.assert_spaces.return_value = [SimpleNamespace(project_id="p")]
    db.transaction.side_effect = lambda *_: nullcontext(object())
    db.savepoint.side_effect = lambda *_: nullcontext()
    db.get_topics_detail.return_value = []
    for kind in TEXT:
        getattr(db, f"search_{kind}_by_fulltext").return_value = []
    for kind in (*TEXT, "turns"):
        getattr(db, f"search_{kind}_by_embedding").return_value = []
    return db


def search_data(db, embed, filters=None, query="sample"):
    service = ProjectRetrieval(RetrievalStore(db), embed)
    try:
        return asyncio.run(service.search(SCOPE, query, "session", ["project"], 3, filters=filters))
    finally:
        service.close()


def search(db, embed, filters=None):
    return search_data(db, embed, filters)["project_mem"]


def test_successful_empty_reads_are_not_failures(db):
    for embed in (None, lambda _: VECTOR):
        data = search_data(db, embed)
        assert set(data) == {"project_mem"}
        assert not any(data["project_mem"].values())


def test_only_message_fulltext_uses_weighted_keywords(db):
    query = "How to debug Redis timeout in REDIS?"
    embed = Mock(return_value=VECTOR)
    data = search_data(db, embed, query=query)

    assert "degraded" not in data
    embed.assert_called_once_with(query)
    assert db.search_episodes_by_fulltext.call_args.args[2] == query
    assert db.search_topics_by_fulltext.call_args.args[2] == query
    assert db.search_message_rows_by_fulltext.call_count == 1
    assert db.search_message_rows_by_fulltext.call_args.args[2] == "redis timeout debug"
    assert db.search_message_rows_by_embedding.call_args.args[2] == VECTOR.values
    assert db.search_turns_by_embedding.call_args.args[2] == VECTOR.values


def test_message_bonus_changes_order_without_changing_threshold_or_relativity(db):
    def hit(key, content, score):
        row = SimpleNamespace(
            project_id="p",
            conversation_key="c",
            message_seq=key,
            id=key,
            message_id=key,
            content=content,
            role="user",
        )
        return SimpleNamespace(row=row, score=score)

    db.search_message_rows_by_fulltext.return_value = [
        hit("repeat", "cache " * 9, 0.9),
        hit("coverage", "cache timeout retry", 0.3),
    ]
    with closing(RetrievalStore(db)) as store:
        hits = store.search_messages(SCOPE, "cache timeout retry", None, 2, 0.45)
        assert [h["message_id"] for h in hits] == ["coverage", "repeat"]
        assert [h["relativity"] for h in hits] == pytest.approx([0.75, 0.9])
        filtered = store.search_messages(SCOPE, "cache timeout retry", None, 2, 0.8)
        assert [h["message_id"] for h in filtered] == ["repeat"]


def test_uncertain_message_keywords_keep_one_or_read(db):
    assert "degraded" not in search_data(db, None, query="cache refresh policy")
    assert db.search_message_rows_by_fulltext.call_count == 1
    assert db.search_message_rows_by_fulltext.call_args.args[2] == "refresh policy cache"


@pytest.fixture
def experience():
    card = {
        "task": "export",
        "problem": "timeout",
        "apply_steps": "paginate",
        "apply_conditions": "nightly",
        "failed_attempt": "fullscan",
        "why": "backpressure",
        "anchors": ["export.py"],
        "validation": "quoted evidence",
    }
    now = datetime.now(timezone.utc)
    entry = Experience(
        id="exp",
        space_id="s",
        content="",
        chat_time=now,
        create_time=now,
        user_ids=[],
        extra={"card": card},
    )
    entry.content = _entry_values(entry)[1]
    return entry


def test_experience_embedding_uses_the_same_context_as_fulltext(experience):
    embed = Mock(return_value=[VECTOR.values])
    topic = {"experiences": [{"id": experience.id, "card": experience.extra.card.model_dump()}]}
    index_changeset({"topics": [{"topic": topic, "topicless": True}]}, embed, len(VECTOR.values))
    embed.assert_called_once_with([experience.content])
    assert "fullscan" in experience.content and "quoted evidence" not in experience.content


@pytest.mark.parametrize(
    ("lane", "score", "relativity"), [("fulltext", 0.1, 0.5), ("embedding", 0.9, 0.9)]
)
def test_experience_hits_keep_the_public_summary_and_fields(
    db, experience, lane, score, relativity
):
    method = getattr(db, f"search_entries_by_{lane}")
    method.return_value = [EntryHit(entry=experience, score=score)]
    (hit,) = search_data(db, lambda _: VECTOR, query="fullscan")["project_mem"]["experiences"]
    assert method.call_args.args[2] == ("fullscan" if lane == "fulltext" else VECTOR.values)
    assert hit["relativity"] == pytest.approx(relativity)
    assert hit["content"] == "export｜timeout｜paginate"
    assert hit["task_intent"] == "export"
    assert ProjectExperienceHit.model_validate(hit).model_dump() == hit


def test_experience_details_and_lists_only_show_context_in_the_card(db, experience):
    now = experience.chat_time
    topic = Topic(
        id="topic_x",
        space_id="s",
        topic_name="Exports",
        topic_summary="",
        topic_description="",
        first_chat_time=now,
        last_chat_time=now,
        create_time=now,
        update_time=now,
    )
    experience.topic_ids = [topic.id]
    db.get_entry.return_value = experience
    db.get_topics_detail.return_value = [topic]
    db.list_entries.return_value = SimpleNamespace(total=1, items=[experience])
    with closing(RetrievalStore(db)) as store:
        detail = store.get(SCOPE, experience.id)
        (listed,) = store.list_entries(SCOPE, topic.id, "experience", 1, 10)["entry_detail_list"]
    for item in (detail, listed):
        assert item["content"] == "export｜timeout｜paginate"
        assert item["card"]["failed_attempt"] == "fullscan"
    snapshot = entry_snapshot("experience", experience.model_dump() | experience.extra.model_dump())
    assert snapshot.content == detail["content"]


def test_legacy_experience_snapshot_and_embedding_use_current_card_names():
    item = {
        "id": "older",
        "card": {
            "task_intent": "test",
            "problem": "build",
            "principle": "cache",
            "technical_context": "CI",
            "failed_shape": "rebuild",
        },
    }
    snapshot = entry_snapshot("experience", item)
    assert snapshot.task_intent == "test"
    assert snapshot.content == "test｜build｜cache"
    assert snapshot.card["apply_steps"] == "cache"
    assert topic_item_content("experience", item) == "test｜build｜cache\nCI\nrebuild"


def test_legacy_experience_in_mixed_topic_is_visible_in_overview_detail_and_search(db, experience):
    now = experience.chat_time
    legacy = {
        "task_intent": "test",
        "problem": "build",
        "principle": "cache",
        "technical_context": "CI",
        "failed_shape": "rebuild",
    }
    older = Experience.model_validate(
        {
            **experience.model_dump(),
            "id": "older",
            "content": "test｜build｜cache",
            "extra": {"card": legacy},
        }
    )
    topic = Topic(
        id="topic_x",
        space_id="s",
        topic_name="Build",
        topic_summary="",
        topic_description="",
        first_chat_time=now,
        last_chat_time=now,
        create_time=now,
        update_time=now,
        experiences=[experience, older],
    )
    experience.topic_ids = older.topic_ids = [topic.id]
    db.list_topics.return_value = SimpleNamespace(total=1, items=[topic])
    db.get_topics_detail.return_value = [topic]
    db.get_entry.return_value = older
    db.search_entries_by_fulltext.return_value = [
        EntryHit(entry=entry, topic_id=topic.id, score=0.1) for entry in topic.experiences
    ]
    hits = search_data(db, None, query="cache")
    assert "degraded" not in hits
    by_id = {hit["id"]: hit for hit in hits["project_mem"]["experiences"]}
    assert set(by_id) == {experience.id, older.id}
    assert by_id[older.id]["task_intent"] == "test"
    with closing(RetrievalStore(db)) as store:
        (preview,) = store.list_topics(SCOPE, 1, 20, {})["topic_detail_list"]
        detail = store.get(SCOPE, older.id)
    assert {item["id"] for item in preview["experiences"]} == {experience.id, older.id}
    assert detail["content"] == by_id[older.id]["content"] == "test｜build｜cache"
    assert detail["card"]["apply_conditions"] == "CI"
    assert detail["card"]["failed_attempt"] == "rebuild"
    assert "principle" not in detail["card"]


def test_all_database_reads_aborted_are_not_an_empty_match(db):
    for kind in TEXT:
        getattr(db, f"search_{kind}_by_fulltext").side_effect = QueryAbortedError
    for kind in (*TEXT, "turns"):
        getattr(db, f"search_{kind}_by_embedding").side_effect = QueryAbortedError
    with pytest.raises(RetrievalUnavailableError):
        search_data(db, lambda _: VECTOR)


def test_partial_reads_are_reported_even_when_no_rows_match(db):
    db.search_entries_by_fulltext.side_effect = QueryAbortedError
    db.search_episodes_by_embedding.side_effect = QueryAbortedError
    data = search_data(db, lambda _: VECTOR)
    assert not any(data["project_mem"].values())
    assert set(data["degraded"]) == {"project", "episodes"}


def test_project_splits_text_and_vector_but_evidence_and_episodes_stay_serial(db, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "20")
    first_reads = Barrier(4, timeout=2)
    filters = [object()]
    channels = [
        (
            "topics_by_fulltext",
            "entries_by_fulltext",
        ),
        (
            "topics_by_embedding",
            "entries_by_embedding",
        ),
        ("message_rows_by_fulltext", "message_rows_by_embedding", "turns_by_embedding"),
        ("episodes_by_fulltext", "episodes_by_embedding"),
    ]
    order = {}

    def read(name, first):
        def query(cur, spaces, value, *args, **kwargs):
            order.setdefault(cur, []).append(name)
            if first:
                first_reads.wait()
            return []

        return query

    for channel in channels:
        for name in channel:
            getattr(db, "search_" + name).side_effect = read(name, name == channel[0])

    provider = Mock(return_value=VECTOR)
    data = search_data(db, provider, filters)
    assert "degraded" not in data
    provider.assert_called_once_with("sample")
    assert not first_reads.broken
    assert db.transaction.call_count == 4
    assert {tuple(names) for names in order.values()} == set(channels)
    for channel in channels:
        for name in channel:
            method = getattr(db, "search_" + name)
            method.assert_called_once()
            _, spaces, value = method.call_args.args[:3]
            assert spaces == ["s"]
            assert value == ("sample" if name.endswith("fulltext") else VECTOR.values)
            assert method.call_args.kwargs["filters"] == filters


def test_no_vector_uses_only_three_transactions(db):
    data = search_data(db, None)
    assert "degraded" not in data
    assert db.transaction.call_count == 3
    db.search_entries_by_embedding.assert_not_called()


def test_project_no_spare_connection_runs_both_groups_on_main_cursor(db):
    db.transaction.side_effect = [nullcontext("main"), PoolCapacityError("busy")]
    with closing(RetrievalStore(db)) as store:
        hits, partial = store.recall(SCOPE, "sample", VECTOR, None, 3)
    assert (hits, partial) == ([], False)
    assert db.transaction.call_count == 2
    for kind in ("topics", "entries"):
        for lane in ("fulltext", "embedding"):
            method = getattr(db, f"search_{kind}_by_{lane}")
            method.assert_called_once()
            assert method.call_args.args[0] == "main"


def test_waiting_for_embedding_does_not_borrow_connections(db, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "10")
    started = Event()
    release = Event()
    checkout = Event()

    def transaction(*args):
        checkout.set()
        return nullcontext(object())

    def embed(_):
        started.set()
        release.wait(2)
        return VECTOR

    db.transaction.side_effect = transaction

    async def run():
        with closing(ProjectRetrieval(RetrievalStore(db), embed)) as service:
            task = asyncio.create_task(service.search(SCOPE, "sample", None, ["project"], 3))
            try:
                assert await asyncio.to_thread(started.wait, 1)
                assert not await asyncio.to_thread(checkout.wait, 0.08)
            finally:
                release.set()
                result = await task
            assert "degraded" not in result
            assert db.transaction.call_count == 4

    asyncio.run(run())


@pytest.mark.parametrize(
    ("setting", "capacity"), [(None, 12), ("8", 8), ("16", 16), ("bad", 12), ("0", 12), ("17", 12)]
)
def test_provider_pool_and_admission_share_one_limit(db, monkeypatch, setting, capacity):
    if setting is None:
        monkeypatch.delenv("MEMOS_PROJECT_SEARCH_PROVIDER_WORKERS", raising=False)
    else:
        monkeypatch.setenv("MEMOS_PROJECT_SEARCH_PROVIDER_WORKERS", setting)

    started = Barrier(capacity + 1, timeout=3)
    release = Event()

    def hold():
        started.wait()
        release.wait(3)

    with closing(ProjectRetrieval(RetrievalStore(db))) as service:
        try:
            jobs = [service._submit_provider(hold) for _ in range(capacity)]
            started.wait()
            with pytest.raises(TimeoutError):
                service._submit_provider(lambda: None)
        finally:
            release.set()
        for job in jobs:
            job.result(timeout=1)


def test_busy_provider_can_recover_without_falling_back_to_text(db, monkeypatch):
    monkeypatch.delenv("MEMOS_PROJECT_SEARCH_PROVIDER_WORKERS", raising=False)
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "5")
    provider = Mock(return_value=VECTOR)

    async def run():
        with closing(ProjectRetrieval(RetrievalStore(db), provider)) as service:
            # Simulate a full provider pool at the start of this search.
            for _ in range(12):
                assert service.provider_slots.acquire(blocking=False)
            task = asyncio.create_task(service.search(SCOPE, "sample", None, ["project"], 3))
            try:
                await asyncio.sleep(0.05)
                db.transaction.assert_not_called()
                provider.assert_not_called()
            finally:
                for _ in range(12):
                    service.provider_slots.release()
                data = await task
            assert "degraded" not in data
            provider.assert_called_once_with("sample")
            db.search_turns_by_embedding.assert_called_once()

    asyncio.run(run())


def test_saturated_provider_times_out_to_text_without_calling_embed(db, monkeypatch):
    monkeypatch.delenv("MEMOS_PROJECT_SEARCH_PROVIDER_WORKERS", raising=False)
    # Allow for CI thread scheduling between the embedding timeout and text fallback.
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "5")
    provider = Mock(return_value=VECTOR)
    with closing(ProjectRetrieval(RetrievalStore(db), provider)) as service:
        for _ in range(12):
            assert service.provider_slots.acquire(blocking=False)
        result = asyncio.run(service.search(SCOPE, "sample", None, ["project"], 3))
        assert result["degraded"] == ["vector"]
        provider.assert_not_called()
        for kind in TEXT:
            getattr(db, f"search_{kind}_by_fulltext").assert_called_once()


def test_cancel_during_embedding_does_not_start_late_queries(db, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "5")
    started = Event()
    release = Event()

    def embed(_):
        started.set()
        release.wait(2)
        return VECTOR

    async def run():
        with closing(ProjectRetrieval(RetrievalStore(db), embed)) as service:
            task = asyncio.create_task(service.search(SCOPE, "sample", None, ["project"], 3))
            try:
                assert await asyncio.to_thread(started.wait, 1)
                await asyncio.sleep(0.02)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            finally:
                release.set()
            await asyncio.sleep(0.05)
            db.transaction.assert_not_called()

    asyncio.run(run())


def test_unavailable_embedding_keeps_all_fulltext_queries(db):
    data = search_data(db, Mock(side_effect=TimeoutError))
    assert data["degraded"] == ["vector"]
    for kind in TEXT:
        getattr(db, f"search_{kind}_by_fulltext").assert_called_once()
    for kind in (*TEXT, "turns"):
        getattr(db, f"search_{kind}_by_embedding").assert_not_called()


@pytest.fixture
def episode():
    return SimpleNamespace(
        id="ep",
        space_id="s",
        topic_ids=[],
        episode_summary="summary",
        create_time=datetime.now(timezone.utc),
    )


@pytest.mark.parametrize("failure", [QueryAbortedError, ValueError])
def test_failed_vector_queries_keep_text_and_independent_turn_matches(db, episode, failure):
    db.search_episodes_by_fulltext.return_value = [SimpleNamespace(episode=episode, score=0.2)]
    db.search_episodes_by_embedding.side_effect = QueryAbortedError("timeout")
    db.search_message_rows_by_embedding.side_effect = failure("unavailable")
    row = SimpleNamespace(
        id="turn",
        project_id="p",
        message_id="m",
        conversation_key="session",
        message_seq=1,
        role="user",
        content="sample",
    )
    db.search_turns_by_embedding.return_value = [SimpleNamespace(row=row, score=0.9)]
    data = search_data(db, lambda _: VECTOR)
    assert set(data["degraded"]) == {"evidence", "episodes"}
    project = data["project_mem"]
    assert [ep["id"] for ep in project["episodes"]] == ["ep"]
    assert [msg["message_id"] for msg in project["messages"]] == ["m"]


def test_failed_text_read_keeps_vector_match(db, episode):
    db.search_episodes_by_fulltext.side_effect = QueryAbortedError("timeout")
    db.search_episodes_by_embedding.return_value = [SimpleNamespace(episode=episode, score=0.9)]
    project = search(db, lambda _: VECTOR)
    assert [ep["id"] for ep in project["episodes"]] == ["ep"]


def test_slow_vector_read_does_not_consume_the_entire_channel_budget(db, episode, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    release = Event()

    def stalled(*args, **kwargs):
        release.wait(2)
        return []

    db.search_episodes_by_fulltext.return_value = [SimpleNamespace(episode=episode, score=0.2)]
    db.search_episodes_by_embedding.side_effect = stalled
    try:
        project = search(db, lambda _: VECTOR)
        db.search_episodes_by_embedding.assert_called_once()
        assert [ep["id"] for ep in project["episodes"]] == ["ep"]
    finally:
        release.set()


def test_no_read_worker_is_reserved_for_an_unavailable_vector(db, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor

    # Allow for CI thread scheduling between the embedding timeout and text fallback.
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "5")
    started = Event()
    release = Event()

    def embed(_):
        started.set()
        release.wait(5)
        return VECTOR

    async def run():
        with closing(ProjectRetrieval(RetrievalStore(db), embed)) as service:
            service.readers.shutdown()
            service.readers = ThreadPoolExecutor(2)
            task = asyncio.create_task(service.search(SCOPE, "sample", None, ["project"], 3))
            try:
                assert await asyncio.to_thread(started.wait, 1)
                await asyncio.sleep(0.04)
                assert service.readers.submit(lambda: True).result(timeout=0.4)
                assert (await task)["degraded"] == ["vector"]
            finally:
                release.set()
                await task
        for kind in (*TEXT, "turns"):
            getattr(db, f"search_{kind}_by_embedding").assert_not_called()

    asyncio.run(run())


def test_text_channels_can_finish_while_event_loop_is_blocked(db, monkeypatch):
    from queue import Queue

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "5")
    started = Event()
    release = Event()
    completed = Queue()

    def embed(_):
        started.set()
        release.wait(5)
        return VECTOR

    async def run():
        with closing(ProjectRetrieval(RetrievalStore(db), embed)) as service:
            submit = service.readers.submit

            def track_read(*args, **kwargs):
                future = submit(*args, **kwargs)
                future.add_done_callback(completed.put)
                return future

            monkeypatch.setattr(service.readers, "submit", track_read)
            task = asyncio.create_task(service.search(SCOPE, "sample", None, ["project"], 3))
            try:
                assert await asyncio.to_thread(started.wait, 1)
                # Deliberately block the loop until all three text readers finish.
                # A dispatch that needs the loop to wake up cannot pass this check.
                for _ in range(3):
                    completed.get(timeout=3).result()
                assert (await task)["degraded"] == ["vector"]
            finally:
                release.set()
                await task

    asyncio.run(run())


def test_parallel_worker_setup_failure_falls_back_to_primary(db):
    from memos.project_dbs.exceptions import ProjectDBError

    db.transaction.side_effect = [nullcontext("main"), ProjectDBError("cannot connect")]
    with closing(RetrievalStore(db)) as store:
        assert store.recall(SCOPE, "sample", VECTOR, None, 3) == ([], False)
    db.search_topics_by_embedding.assert_called_once()
    db.search_entries_by_embedding.assert_called_once()


def test_project_wait_for_vector_group_is_bounded(db):
    from time import monotonic

    from memos.project_memory.store import ChannelRead

    finished = Event()

    def stalled(*args, **kwargs):
        finished.wait(3)
        return []

    db.search_topics_by_embedding.side_effect = stalled
    start = monotonic()
    try:
        with closing(RetrievalStore(db)) as store:
            state = ChannelRead(start + 0.15, VECTOR)
            assert store.recall(SCOPE, "sample", state, None, 3) == ([], True)
            assert monotonic() - start < 1
            db.search_entries_by_embedding.assert_not_called()
    finally:
        finished.set()


@pytest.mark.parametrize("scale", [1, 3])
def test_search_deadlines_use_validation_slack_without_extending_the_hard_limit(monkeypatch, scale):
    from memos.project_memory.retrieval import _SearchBudget

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", str(scale))
    start = 10
    fast = _SearchBudget(start, start + 0.01 * scale)
    assert fast.vector_deadline == pytest.approx(start + 0.26 * scale)
    assert fast.project_deadline(start + 0.06 * scale) == pytest.approx(start + 0.36 * scale)
    assert fast.project_deadline(start + 0.21 * scale) == pytest.approx(start + 0.46 * scale)
    # A delayed worker must not turn its own queue time into an unlimited extension.
    assert fast.project_deadline(start + 0.8 * scale) == pytest.approx(start + 0.50 * scale)
    slow = _SearchBudget(start, start + 0.25 * scale)
    assert slow.vector_deadline == pytest.approx(start + 0.43 * scale)
    assert slow.project_deadline(slow.vector_deadline) == pytest.approx(start + 0.50 * scale)


def test_slow_embedding_leaves_a_shared_sql_window_for_all_three_channels(db, monkeypatch):
    from time import monotonic

    from memos.project_dbs.pool import remaining_seconds

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    # Simulate the embedding time without sleeping or depending on CI load.
    start = monotonic()
    now = [start]
    for module in ("project_memory.store", "project_memory.retrieval", "project_dbs.pool"):
        monkeypatch.setattr(f"memos.{module}.monotonic", lambda: now[0])
    observed = []

    def embed(_):
        now[0] += 0.2
        return VECTOR

    def checkout(*_):
        observed.append(remaining_seconds())
        return nullcontext(object())

    db.transaction.side_effect = checkout
    assert "degraded" not in search_data(db, embed)
    # Parent channels get 230 ms for reads and 20 ms for finishing.
    assert sorted(observed) == pytest.approx([0.23, 0.25, 0.25, 0.25])


@pytest.mark.parametrize(
    ("operation", "window_ms", "expected"),
    [
        ("messages", 200, [110, 150, 140]),
        ("focused", 200, [65, 45, 150, 140]),
        ("messages", 60, [20, 30, 60]),
        ("episodes", 200, [120, 120]),
        ("episodes", 60, [30, 60]),
        ("project_serial", 200, [65, 110, 140, 140]),
        ("project_serial", 80, [20, 80 / 3, 40, 80]),
        ("project_text", 200, [155, 200]),
        ("messages_text", 200, [200]),
    ],
)
def test_serial_reads_reserve_time_and_reuse_unused_shares(
    db, monkeypatch, operation, window_ms, expected
):
    from memos.project_memory.store import ChannelRead

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    monkeypatch.setattr("memos.project_memory.store.monotonic", lambda: 10)
    state = ChannelRead(10 + window_ms / 1000, None if operation.endswith("_text") else VECTOR)
    with closing(RetrievalStore(db)) as store:
        if operation.startswith("project"):
            monkeypatch.setattr(store, "_start_vectors", lambda *_: None)
            store.recall(SCOPE, "sample", state, None, 3)
        elif operation == "episodes":
            store.search_episodes(SCOPE, "sample", state, 3, 0.45)
        else:
            query = "current policy on exports" if operation == "focused" else "sample"
            store.search_messages(SCOPE, query, state, 3, 0.45)
    assert [call.args[1] for call in db.savepoint.call_args_list] == pytest.approx(expected)
    assert not state.partial


def test_queued_embedding_recovers_only_actual_queue_time(monkeypatch):
    from memos.project_memory.retrieval import _SearchBudget

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    window = _SearchBudget(0, 0)
    assert window.queued_vector_deadline(0) == pytest.approx(0.250)
    assert window.queued_vector_deadline(0.025) == pytest.approx(0.275)
    assert window.queued_vector_deadline(0.120) == pytest.approx(0.320)
    assert window.project_deadline(0.320) - window.finish_margin - 0.320 == pytest.approx(0.160)
    # Late validation already used the available slack.
    slow = _SearchBudget(0, 0.25)
    assert slow.queued_vector_deadline(0.36) == slow.vector_deadline


def test_vector_slot_wait_does_not_discard_an_on_time_embedding(db, monkeypatch):
    from time import monotonic

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    now = [monotonic()]
    for module in ("project_memory.store", "project_memory.retrieval", "project_dbs.pool"):
        monkeypatch.setattr(f"memos.{module}.monotonic", lambda: now[0])

    def embed(_):
        now[0] += 0.15
        return VECTOR

    with closing(ProjectRetrieval(RetrievalStore(db), embed)) as service:
        original = service._submit_provider

        def saturated(*args, wait=0):
            if wait == 0:
                raise TimeoutError
            now[0] += 0.15
            return original(*args)

        monkeypatch.setattr(service, "_submit_provider", saturated)
        result = asyncio.run(service.search(SCOPE, "sample", None, ["project"], 3))
        assert "degraded" not in result
        db.search_turns_by_embedding.assert_called_once()


def test_project_reserves_vector_time_if_parallel_checkout_fails_during_text(db, monkeypatch):
    from concurrent.futures import Future

    from memos.project_memory.store import ChannelRead

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    monkeypatch.setattr("memos.project_memory.store.monotonic", lambda: 10)
    sibling = Future()

    def complete_setup(*args, **kwargs):
        sibling.set_result(None)  # The optional checkout lost a race for capacity.
        return []

    db.search_topics_by_fulltext.side_effect = complete_setup
    with closing(RetrievalStore(db)) as store:
        monkeypatch.setattr(store, "_start_vectors", lambda *_: sibling)
        assert store.recall(SCOPE, "sample", ChannelRead(10.20, VECTOR), None, 3) == ([], False)
    assert [call.args[1] for call in db.savepoint.call_args_list] == pytest.approx(
        [155, 110, 140, 140]
    )


def test_direct_reads_share_the_same_scaled_search_window(db, monkeypatch):
    from memos.project_memory.store import _SerialReads

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "2")
    monkeypatch.setattr("memos.project_memory.store.monotonic", lambda: 10)
    assert _SerialReads(db, object(), VECTOR).state.read_deadline == pytest.approx(10.70)
