"""The row-vector fast path: row and turn vectors written right after acceptance, the timer's
backfill of pending vectors, and the rows of attachment text parsed later (PostgreSQL)."""

import json
import time

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.project_memory.add_queue import QueueSettings
from memos.project_memory.add_runtime import EpisodeAddRuntime, RuntimeSettings
from tests.project_memory import test_add_runtime


store = test_add_runtime.store
add_store = test_add_runtime.add_store


class Embedder:
    """dim-3 vectors; fails whole batches, or everything, on demand."""

    def __init__(self, *, batch_fails=False, down=False):
        self.batch_fails, self.down, self.calls = batch_fails, down, []

    def __call__(self, texts):
        self.calls.append(list(texts))
        if self.down or (self.batch_fails and len(texts) > 1):
            raise RuntimeError("embedding service unavailable")
        return [[1.0, float(len(text) % 7), 0.5] for text in texts]


def _runtime(store, project_db, embedder, **kwargs):
    return EpisodeAddRuntime(
        store, Mock(), project_db, RuntimeSettings(),
        queue_settings=QueueSettings(worker=False), embedder=embedder, **kwargs,
    )  # fmt: skip


def _request(*messages, session="chat"):
    return SimpleNamespace(user_id="member", space_ids=["test"], session_id=session,
                           messages=list(messages))  # fmt: skip


CALL = [{"id": "c1", "type": "function",
         "function": {"name": "bash", "arguments": json.dumps({"command": "pytest -q"})}}]  # fmt: skip
TURN = (
    {"role": "user", "message_id": "q", "content": "Why does the pool time out?"},
    {"role": "tool", "message_id": "t", "tool_call_id": "c1", "tool_calls": CALL,
     "content": "FAILED test_pool"},
    {"role": "assistant", "message_id": "a", "content": "The pool size was 10; raised it to 20."},
)  # fmt: skip


def _rows(store):
    with store.transaction(readonly=True) as cur:
        cur.execute(
            """SELECT chunk_seq, message_id, chunk_kind, source_path, prefix, content,
                      embed_status, embed_attempt, embedding IS NOT NULL AS embedded,
                      turn_embedding IS NOT NULL AS turn_embedded
               FROM messages ORDER BY chunk_seq"""
        )
        return cur.fetchall()


def test_row_and_turn_vectors_are_written_before_the_add_returns(store, project_db):
    embedder = Embedder()
    runtime = _runtime(store, project_db, embedder)
    accepted = runtime.accept(_request(*TURN))
    assert accepted["status"] == "running"
    rows = _rows(store)
    # A dialog row per user/assistant message, a tool row for the reply and one full-text-only
    # row for the call's arguments.
    assert [(r["chunk_kind"], r["embed_status"]) for r in rows] == [
        ("dialog", "done"),
        ("tool", "done"),
        ("tool", "skipped"),
        ("dialog", "done"),
    ]
    assert all(r["embedded"] and r["embed_attempt"] == 1 for r in rows if r["embedded"])
    # The turn's vector is written to every row of the turn.
    assert all(r["turn_embedded"] for r in rows)
    assert rows[1]["prefix"].endswith("| tool | tool=bash cmd=pytest -q")
    # One batch of the three pending rows, then the closed turn's vector.
    assert [len(call) for call in embedder.calls] == [3, 1]
    assert embedder.calls[0][1].startswith(rows[1]["prefix"])
    # The open Episode makes them readable in its Space right away.
    hits = project_db.search_message_rows_by_fulltext(None, ["test"], "pool")
    assert {h.row.content for h in hits} >= {"Why does the pool time out?"}
    # A re-delivered message is stored again as new rows.
    runtime.accept(_request(*TURN))
    assert len(_rows(store)) == 8


def test_bad_sample_is_isolated_only_in_backfill(store, project_db):
    good = Embedder()

    def embed(texts):
        if any("FAILED" in text and " | tool | " in text for text in texts):
            raise ValueError("bad sample")
        return good(texts)

    backend = Mock(side_effect=embed)
    runtime = _runtime(store, project_db, backend)
    runtime.accept(_request(*TURN))
    assert backend.call_count == 2
    assert runtime.vectors.backfill() == 2
    assert [r["embed_status"] for r in _rows(store)] == ["done", "failed", "skipped", "done"]


@pytest.mark.parametrize("count", [1, 8, 32])
def test_no_per_turn_reads_or_outage_fanout(store, project_db, count, monkeypatch):
    backend = Embedder(down=True)
    runtime = _runtime(store, project_db, backend)
    read = Mock(wraps=project_db.list_turn_messages)
    monkeypatch.setattr(project_db, "list_turn_messages", read)
    runtime.accept(
        _request(
            *[
                {"role": "user", "message_id": str(i), "content": f"question {i}"}
                for i in range(count)
            ]
        )
    )
    # Only the final user-led Turn can still receive more messages.
    assert [len(batch) for batch in backend.calls] == ([count, count - 1] if count > 1 else [1])
    failed_batches = list(backend.calls)
    assert not read.called
    assert runtime.vectors.backlog()["waiting"] == 2 * count - 1
    backend.down = False
    assert runtime.vectors.backfill() == 2 * count - 1
    assert runtime.vectors.backlog()["waiting"] == 0
    assert backend.calls == failed_batches * 2


def test_slow_fast_path_returns_and_timer_does_not_duplicate_work(store, project_db):
    started, release = Event(), Event()
    backend = Embedder()

    def embed(texts):
        started.set()
        release.wait(4)
        return backend(texts)

    runtime = _runtime(store, project_db, embed)
    with ThreadPoolExecutor() as pool:
        request = pool.submit(runtime.accept, _request(TURN[0], session=None))
        try:
            assert started.wait(2)
            assert request.result(timeout=1)["success"]
            assert runtime.vectors.backfill() == 0
        finally:
            release.set()
    for _ in range(100):
        if _rows(store)[0]["turn_embedded"]:
            break
        time.sleep(0.01)
    assert _rows(store)[0]["turn_embedded"]
    assert len(backend.calls) == 2


def test_changed_turn_discards_stale_results(store, project_db):
    backend = Embedder()

    def embed(texts):
        if not backend.calls:
            with store.transaction() as cur:
                cur.execute("UPDATE messages SET content='changed', source_end=7")
        return backend(texts)

    runtime = _runtime(store, project_db, embed)
    runtime.accept(_request(TURN[0], session=None))
    assert not _rows(store)[0]["embedded"] and not _rows(store)[0]["turn_embedded"]
    assert runtime.vectors.backfill() == 2
    assert all("changed" in batch[0] for batch in backend.calls[-2:])


def test_embedding_outage_leaves_rows_pending_for_the_timer(store, project_db):
    embedder = Embedder(down=True)
    runtime = _runtime(store, project_db, embedder)
    assert runtime.accept(_request(*TURN))["success"]
    rows = _rows(store)
    assert [r["embed_status"] for r in rows] == ["failed", "failed", "skipped", "failed"]
    assert all(r["embed_attempt"] == 1 for r in rows if r["embed_status"] != "skipped")
    embedder.down = False
    # One pass of the queue timer: closing, Formation, and the vector backfill.
    runtime._stopped.wait = lambda _seconds: runtime._stopped.set()
    runtime._run_timer()
    rows = _rows(store)
    assert [r["embed_status"] for r in rows] == ["done", "done", "skipped", "done"]
    assert all(r["embed_attempt"] == 2 for r in rows if r["embed_status"] != "skipped")
    assert runtime.vectors.backfill() == 0


def test_without_an_embedder_rows_wait_and_the_add_still_succeeds(store, project_db):
    runtime = _runtime(store, project_db, None)
    assert runtime.accept(_request(*TURN))["success"]
    assert {r["embed_status"] for r in _rows(store)} == {"pending", "skipped"}
    assert runtime.vectors.backfill() == 0


def test_attachment_text_becomes_rows_when_parsed(store, project_db):
    runtime = _runtime(store, project_db, Embedder(),
                       image_parser=lambda url, context: "A chart of pool waits by hour")  # fmt: skip
    message = {
        "role": "user",
        "message_id": "with-files",
        "content": [
            {"type": "text", "text": "Both files"},
            {"type": "file", "file": {"file_data": "# Pool\nSize 20.", "filename": "pool.md"}},
            {"type": "image_url", "image_url": {"url": "https://cdn.example/waits.png"}},
        ],
    }
    runtime.accept(_request(message))
    runtime.attachments.close(wait=True)
    rows = _rows(store)
    assert [r["source_path"] for r in rows] == [
        "/content",
        "/attachments/0/text",
        "/attachments/1/text",
    ]
    assert rows[1]["prefix"].endswith("| user | pool.md | Pool")
    assert rows[2]["content"] == "A chart of pool waits by hour"
    # The text of parsed attachments is eligible immediately, the Turn is still open.
    assert all(r["embedded"] and not r["turn_embedded"] for r in rows)
    assert runtime.vectors.backfill() == 0
    # Parsed once: another completion of the same message adds nothing.
    runtime.attachments.close(wait=True)
    assert len(_rows(store)) == 3
    runtime.accept(_request(TURN[2]))
    assert all(r["turn_embedded"] for r in _rows(store))


def test_turn_summary_uses_english_labels_without_changing_the_fallback():
    from memos.project_memory.add_turns import turn_skeleton
    from memos.project_memory.add_vectors import SourceVectors
    from memos.project_memory.judge import ModelHub
    from tests.project_memory.test_model_hub import FakeLLM

    llm = FakeLLM({"turn_summary": "The pool size was raised."})
    vectors = SourceVectors(Mock(), Mock(), None, mode="summary", hub=ModelHub(llm=llm))
    assert vectors._turn_text(list(TURN)) == llm.payload["turn_summary"]
    system, user = llm.calls[0]
    assert "language of the user's input" in system["content"]
    assert user["content"].startswith("Member: Why does the pool time out?")
    assert "Tools: bash" in user["content"] and "Agent: The pool size" in user["content"]

    llm.payload = {}
    messages = [{"role": "user", "content": "请保留原文中的成员：标签"}]
    assert vectors._turn_text(messages) == turn_skeleton(messages)
    assert llm.calls[-1][1]["content"] == "Member: 请保留原文中的成员：标签"


@pytest.mark.parametrize(
    "failure",
    [TimeoutError(), ConnectionError(), type("RateLimit", (Exception,), {"status_code": 429})()],
)
def test_backfill_does_not_split_service_errors(store, project_db, failure):
    backend = Mock(side_effect=failure)
    runtime = _runtime(store, project_db, backend)
    runtime.accept(_request(*TURN))
    assert runtime.vectors.backfill() == 0
    assert backend.call_count == 4
    backend.side_effect = Embedder()
    assert runtime.vectors.backfill() == 4


def test_failed_turn_write_preserves_row_vectors_and_rebuilds_long_tools(
    store, project_db, monkeypatch
):
    backend = Embedder()
    runtime = _runtime(store, project_db, backend)
    tool = dict(TURN[1], content="start" + "an output line\n" * 2400 + "end")
    with monkeypatch.context() as patch:
        patch.setattr(project_db, "set_turn_vectors", Mock(side_effect=ConnectionError()))
        runtime.accept(_request(TURN[0], tool, TURN[2]))
    rows = _rows(store)
    assert all(r["embedded"] for r in rows if r["embed_status"] != "skipped")
    assert not any(r["turn_embedded"] for r in rows)
    assert runtime.vectors.backfill() == 1
    assert len(backend.calls) == 3
    assert backend.calls[1] == backend.calls[2]
    key = project_db.list_pending_turns()
    assert not key
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT project_id, conversation_key, turn_seq FROM messages LIMIT 1")
        turn = cur.fetchone()
    original = project_db.list_turn_messages(**turn)
    assert backend.calls[1] == [runtime.vectors._turn_text([m.model_dump() for m in original])]


def test_slow_turn_vector_does_not_delay_row_search(store, project_db):
    started, release = Event(), Event()
    backend = Embedder()

    def embed(texts):
        if texts[0].startswith("Member:"):
            started.set()
            release.wait(5)
        return backend(texts)

    runtime = _runtime(store, project_db, embed)
    try:
        assert runtime.accept(_request(*TURN))["success"]
        assert started.wait(2)
        hits = project_db.search_message_rows_by_embedding(None, ["test"], [1, 1, 1])
        assert {hit.row.message_id for hit in hits} == {"q", "t", "a"}
        assert not project_db.search_turns_by_embedding(None, ["test"], [1, 1, 1])
    finally:
        release.set()
    for _ in range(100):
        if all(row["turn_embedded"] for row in _rows(store)):
            break
        time.sleep(0.01)
    assert all(row["turn_embedded"] for row in _rows(store))


def test_slow_first_fragment_does_not_block_or_lose_later_row_vectors(store, project_db):
    started, release = Event(), Event()
    backend = Embedder()

    def embed(texts):
        if not started.is_set():
            started.set()
            release.wait(5)
        return backend(texts)

    runtime = _runtime(store, project_db, embed)
    try:
        assert runtime.accept(_request(TURN[0]))["success"]
        assert started.wait(2)
        runtime.accept(_request(TURN[1]))
        hits = project_db.search_message_rows_by_embedding(None, ["test"], [1, 1, 1])
        assert [hit.row.content for hit in hits] == ["FAILED test_pool"]
    finally:
        release.set()
    for _ in range(100):
        if _rows(store)[0]["embedded"]:
            break
        time.sleep(0.01)
    assert [row["embed_attempt"] for row in _rows(store)] == [1, 1, 0]


def test_unfinished_turn_is_searchable_without_running_summary_or_turn_embedding(store, project_db):
    backend = Embedder()
    runtime = _runtime(store, project_db, backend)
    runtime.vectors.mode = "summary"
    runtime.hub.write.return_value = {"turn_summary": "Complete pool fix"}
    call = {"role": "assistant", "content": "", "tool_calls": CALL}
    result = {k: v for k, v in TURN[1].items() if k != "tool_calls"}
    for message in (TURN[0], call, result):
        runtime.accept(_request(message))
        assert not runtime.hub.write.called
        assert not any(r["turn_embedded"] for r in _rows(store))
        assert runtime.vectors.backfill() == 0
        assert not project_db.list_pending_turns()
        assert not runtime.vectors.backlog()["waiting"]
    assert [len(batch) for batch in backend.calls] == [1, 1]
    assert "Why does the pool time out?" in backend.calls[0][0]
    assert "FAILED test_pool" in backend.calls[1][0]
    assert not project_db.search_turns_by_embedding(None, ["test"], [1, 1, 1])
    assert project_db.search_message_rows_by_fulltext(None, ["test"], "pool")
    hits = project_db.search_message_rows_by_embedding(None, ["test"], [1, 1, 1])
    assert {hit.row.message_id for hit in hits} == {"q", "t"}
    runtime.accept(_request(TURN[2]))
    runtime.hub.write.assert_called_once()
    text = runtime.hub.write.call_args.kwargs["placeholders"]["{turn}"]
    assert all(m["content"] in text for m in TURN)
    assert backend.calls[-1] == ["Complete pool fix"]
    assert len(backend.calls) == 4
    assert all(r["turn_embedded"] for r in _rows(store))
    assert len(project_db.search_turns_by_embedding(None, ["test"], [1, 1, 1])) == 1


def test_next_user_and_flush_fill_only_the_turns_they_seal(store, project_db):
    backend = Embedder()
    runtime = _runtime(store, project_db, backend)
    runtime.accept(_request(TURN[0]))
    runtime.accept(_request(TURN[0], session="other"))
    runtime.accept(_request({"role": "user", "content": "Second question"}))
    hits = project_db.search_turns_by_embedding(None, ["test"], [1, 1, 1])
    assert [(h.row.conversation_key, h.row.turn_seq) for h in hits] == [("chat", 1)]
    runtime.flush("test", "chat")
    hits = project_db.search_turns_by_embedding(None, ["test"], [1, 1, 1])
    assert {(h.row.conversation_key, h.row.turn_seq) for h in hits} == {("chat", 1), ("chat", 2)}
    assert len(backend.calls) == 5


def test_open_turn_does_not_starve_other_backfill_work(store, project_db):
    backend = Embedder()
    runtime = _runtime(store, project_db, backend)
    runtime.accept(_request(TURN[0]))
    backend.down = True
    runtime.accept(_request(*TURN, session="other"))
    backend.down = False
    assert runtime.vectors.backfill(limit=1) == 4
    assert runtime.vectors.backlog()["waiting"] == 0
    hits = project_db.search_turns_by_embedding(None, ["test"], [1, 1, 1])
    assert [hit.row.conversation_key for hit in hits] == ["other"]


def test_new_turn_does_not_reload_completed_history(store, project_db, monkeypatch):
    from memos.project_memory import add_vectors

    runtime = _runtime(store, project_db, Embedder())
    runtime.accept(_request(*TURN))
    spy = Mock(wraps=add_vectors._versions)
    monkeypatch.setattr(add_vectors, "_versions", spy)
    runtime.accept(_request(TURN[0]))
    assert not any(call.args[0] for call in spy.call_args_list)


def test_backfill_bounds_row_claims_even_within_one_turn(store, project_db, monkeypatch):
    from memos.project_memory import add_vectors

    backend = Embedder()
    runtime = _runtime(store, project_db, backend)
    runtime.acceptance.accept(_request(*TURN))
    monkeypatch.setattr(add_vectors, "ROW_BATCH_SIZE", 2, raising=False)
    assert runtime.vectors.backfill() == 4
    assert [len(batch) for batch in backend.calls] == [2, 1, 1]
    assert all(r["turn_embedded"] for r in _rows(store))


@pytest.mark.parametrize(
    "message",
    [
        {"role": "tool", "tool_call_id": "empty", "content": ""},
        {"role": "user", "content": "   "},
    ],
)
def test_empty_turn_is_traceable_without_model_input(store, project_db, message):
    from memos.project_memory.add_extraction import extract_episode

    embedder = Embedder()
    runtime = _runtime(store, project_db, embedder)
    result = runtime.accept(_request(message, session=None))
    assert result["task_id"]
    assert not embedder.calls
    assert runtime.vectors.backlog()["waiting"] == 0
    hub = Mock()
    assert extract_episode(hub, {}, [{**message, "message_id": "m"}])["extract_status"] == "skipped"
    assert not hub.mock_calls


@pytest.mark.parametrize("mode", ["skeleton", "summary"])
def test_blank_continuation_skips_models_without_suppressing_other_turns(store, project_db, mode):
    backend = Embedder()
    runtime = _runtime(store, project_db, backend)
    runtime.vectors.mode = mode
    runtime.hub.write.return_value = {"turn_summary": "Pool configuration"}
    first = runtime.accept(_request({"role": "user", "content": "   "}))
    second = runtime.accept(_request({"role": "assistant", "content": "\t"}))
    assert first["task_id"] != second["task_id"]
    runtime.flush("test")
    assert not backend.calls
    assert not runtime.hub.write.called
    assert runtime.vectors.backlog()["waiting"] == 0
    assert all(not row["turn_embedded"] for row in _rows(store))

    runtime.accept(_request(TURN[0]))
    runtime.accept(_request({"role": "assistant", "content": "  "}))
    runtime.flush("test")
    assert all(text.strip() for batch in backend.calls for text in batch)
    assert sum(row["turn_embedded"] for row in _rows(store)) == 2
