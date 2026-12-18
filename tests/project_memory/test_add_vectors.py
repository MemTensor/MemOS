"""The row-vector fast path: row and turn vectors written right after acceptance, the timer's
backfill of pending vectors, and the rows of attachment text parsed later (PostgreSQL)."""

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


def test_a_failed_batch_falls_back_to_one_call_per_row(store, project_db):
    embedder = Embedder(batch_fails=True)
    _runtime(store, project_db, embedder).accept(_request(*TURN))
    assert [r["embed_status"] for r in _rows(store)] == ["done", "done", "skipped", "done"]
    assert [len(call) for call in embedder.calls] == [3, 1, 1, 1, 1]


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
    # The parse text is not part of the turn vector: the rows copy the turn's existing one.
    assert all(r["turn_embedded"] for r in rows)
    # Parsed once: another completion of the same message adds nothing.
    runtime.attachments.close(wait=True)
    assert len(_rows(store)) == 3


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
