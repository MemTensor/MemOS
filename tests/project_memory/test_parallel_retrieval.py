"""Concurrency and failure isolation of project search."""

import asyncio

from contextlib import nullcontext
from datetime import datetime, timezone
from threading import Barrier, Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.project_dbs.base import BaseProjectDB
from memos.project_dbs.exceptions import QueryAbortedError
from memos.project_memory.index import Vector
from memos.project_memory.retrieval import ProjectRetrieval
from memos.project_memory.store import RetrievalStore, RetrievalUnavailableError, Scope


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


def search_data(db, embed, filters=None):
    service = ProjectRetrieval(RetrievalStore(db), embed)
    try:
        return asyncio.run(
            service.search(SCOPE, "sample", "session", ["project"], 3, filters=filters)
        )
    finally:
        service.close()


def search(db, embed, filters=None):
    return search_data(db, embed, filters)["project_mem"]


def test_successful_empty_reads_are_not_failures(db):
    for embed in (None, lambda _: VECTOR):
        data = search_data(db, embed)
        assert set(data) == {"project_mem"}
        assert not any(data["project_mem"].values())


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


def test_all_nine_queries_overlap_and_only_vectors_wait_for_one_embedding(db, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "20")
    text_started = Barrier(5, timeout=2)
    all_started = Barrier(9, timeout=2)
    filters = [object()]

    def embed(_):
        text_started.wait()
        return VECTOR

    def query(cur, spaces, value, *args, **kwargs):
        if isinstance(value, str):
            text_started.wait()
        all_started.wait()
        return []

    calls = []
    for kind in TEXT:
        calls.append((getattr(db, f"search_{kind}_by_fulltext"), "sample"))
    for kind in (*TEXT, "turns"):
        calls.append((getattr(db, f"search_{kind}_by_embedding"), VECTOR.values))
    for method, _ in calls:
        method.side_effect = query

    provider = Mock(side_effect=embed)
    search(db, provider, filters)
    provider.assert_called_once_with("sample")
    assert not text_started.broken and not all_started.broken
    cursors = set()
    for method, expected in calls:
        method.assert_called_once()
        cur, spaces, value = method.call_args.args[:3]
        assert spaces == ["s"] and value == expected
        assert method.call_args.kwargs["filters"] == filters
        cursors.add(cur)
    assert len(cursors) == 9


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


def test_failed_vector_queries_keep_text_and_independent_turn_matches(db, episode):
    db.search_episodes_by_fulltext.return_value = [SimpleNamespace(episode=episode, score=0.2)]
    db.search_episodes_by_embedding.side_effect = QueryAbortedError("timeout")
    db.search_message_rows_by_embedding.side_effect = QueryAbortedError("timeout")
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
