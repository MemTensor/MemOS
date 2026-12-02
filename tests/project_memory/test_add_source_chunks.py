"""The source-chunk fast path: chunks and vectors written right after acceptance, the timer's
backfill of pending vectors, and chunks of attachment text parsed later (PostgreSQL)."""

import json

from types import SimpleNamespace
from unittest.mock import Mock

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


def _chunks(store):
    with store.transaction(readonly=True) as cur:
        cur.execute(
            """SELECT chunk_seq, chunk_kind, prefix, content, embed_status, embed_attempt,
                      embedding IS NOT NULL AS embedded, source_refs
               FROM message_chunks ORDER BY chunk_seq"""
        )
        return cur.fetchall()


def test_chunks_and_vectors_are_written_before_the_add_returns(store, project_db):
    embedder = Embedder()
    runtime = _runtime(store, project_db, embedder)
    accepted = runtime.accept(_request(*TURN))
    assert accepted["status"] == "running"
    rows = _chunks(store)
    assert [(r["chunk_seq"], r["chunk_kind"]) for r in rows] == [
        (1, "dialog"),
        (2, "tool"),
        (3, "dialog"),
    ]
    assert all(r["embed_status"] == "done" and r["embedded"] and r["embed_attempt"] == 1
               for r in rows)  # fmt: skip
    assert rows[1]["prefix"].endswith("| tool | tool=bash cmd=pytest -q")
    assert len(embedder.calls) == 1  # one batch, prefix with content
    assert embedder.calls[0][1].startswith(rows[1]["prefix"])
    # The open Episode makes them readable in its Space right away.
    hits = project_db.search_chunks_by_fulltext(None, ["test"], "pool")
    assert {h.chunk.content for h in hits} >= {"Why does the pool time out?"}
    # A replay stores nothing new and chunks nothing again.
    runtime.accept(_request(*TURN))
    assert len(_chunks(store)) == 3


def test_a_failed_batch_falls_back_to_one_call_per_chunk(store, project_db):
    embedder = Embedder(batch_fails=True)
    _runtime(store, project_db, embedder).accept(_request(*TURN))
    assert [r["embed_status"] for r in _chunks(store)] == ["done"] * 3
    assert [len(call) for call in embedder.calls] == [3, 1, 1, 1]


def test_embedding_outage_leaves_chunks_pending_for_the_timer(store, project_db):
    embedder = Embedder(down=True)
    runtime = _runtime(store, project_db, embedder)
    assert runtime.accept(_request(*TURN))["success"]
    assert {(r["embed_status"], r["embed_attempt"]) for r in _chunks(store)} == {("pending", 1)}
    embedder.down = False
    # One pass of the queue timer: closing, Formation, and the vector backfill.
    runtime._stopped.wait = lambda _seconds: runtime._stopped.set()
    runtime._run_timer()
    assert {(r["embed_status"], r["embed_attempt"]) for r in _chunks(store)} == {("done", 2)}
    assert runtime.chunks.backfill() == 0


def test_without_an_embedder_chunks_wait_and_the_add_still_succeeds(store, project_db):
    runtime = _runtime(store, project_db, None)
    assert runtime.accept(_request(*TURN))["success"]
    assert {r["embed_status"] for r in _chunks(store)} == {"pending"}
    assert runtime.chunks.backfill() == 0


def test_attachment_text_is_chunked_when_parsed_and_inline_text_at_once(store, project_db):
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
    rows = _chunks(store)
    paths = [r["source_refs"][0]["source_path"] for r in rows]
    assert paths == ["/content", "/attachments/0/text", "/attachments/1/text"]
    assert rows[1]["prefix"].endswith("| user | pool.md | Pool")
    assert rows[2]["content"] == "A chart of pool waits by hour"
    assert {r["embed_status"] for r in rows} == {"done"}
    # Chunked once: another completion of the same message adds nothing.
    assert runtime.chunks.write_attachments(*_key(store, "with-files")) == []
    assert len(_chunks(store)) == 3


def _key(store, message_id):
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT project_id, conversation_key FROM messages WHERE message_id = %s",
            (message_id,),
        )
        row = cur.fetchone()
    return row["project_id"], row["conversation_key"], message_id
