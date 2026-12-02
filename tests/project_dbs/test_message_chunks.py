"""PostgreSQL-only: message_chunks — insert, pending embeddings, visibility-scoped search and
deletion with the messages they cover."""

import uuid

from datetime import datetime, timezone

import pytest

from memos.project_dbs.item import ChunkHit, MessageChunk, SourceRef
from tests.project_dbs.conftest import DIM


NOW = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)


def vec(*head: float) -> list[float]:
    return [*head, *([0.0] * (DIM - len(head)))]


def chunk(
    project, conversation, start, end, content, *, kind="dialog", prefix="", status="pending"
):
    return MessageChunk(
        id=f"chunk-{uuid.uuid4().hex}",
        project_id=project,
        conversation_key=conversation,
        chunk_kind=kind,
        prefix=prefix,
        message_seq_start=start,
        message_seq_end=end,
        source_refs=[SourceRef(message_id=f"m{start}", source_path="/content", start=0, end=4)],
        content=content,
        token_count=3,
        embed_status=status,
    )


@pytest.fixture
def world(pg_db):
    """Space a sees seqs 1-3 of conversation c (two Episodes), space b sees seqs 3-4."""
    h = uuid.uuid4().hex[:8]
    ids = {"p": f"p_{h}", "a": f"{h}_a", "b": f"{h}_b", "other": f"{h}_o", "c": f"c_{h}", "h": h}
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.message_chunks")  # the backfill reads all
        cur.execute(
            """INSERT INTO project_memory.spaces (id, project_id, space_name)
               VALUES (%s, %s, 'a'), (%s, %s, 'b'), (%s, %s, 'o')""",
            (ids["a"], ids["p"], ids["b"], ids["p"], ids["other"], f"other_{h}"),
        )
        for seq in range(1, 5):
            cur.execute(
                """INSERT INTO project_memory.messages (project_id, conversation_key,
                       message_id, message_seq, role, content, chat_time, accept_time, task_id,
                       content_sha256)
                   VALUES (%s, %s, %s, %s, 'user', 'text', now(), now(), 't', 'h')""",
                (ids["p"], ids["c"], f"m{seq}", seq),
            )
        for episode, space, start, end in (
            ("e1", ids["a"], 1, 2),
            ("e2", ids["a"], 3, 3),
            ("e3", ids["b"], 3, 4),
        ):
            cur.execute(
                """INSERT INTO project_memory.episodes (id, space_id, conversation_key,
                       message_seq_start, message_seq_end, first_chat_time, last_chat_time)
                   VALUES (%s, %s, %s, %s, %s, now(), now())""",
                (f"{h}_{episode}", space, ids["c"], start, end),
            )
    return ids


def test_insert_assigns_conversation_seqs_and_reads_pending(pg_db, world):
    p, c = world["p"], world["c"]
    first = pg_db.insert_chunks(None, [chunk(p, c, 1, 2, "rollback plan for the deploy")])
    second = pg_db.insert_chunks(
        None,
        [
            chunk(p, c, 3, 3, "error: connection refused", kind="tool", prefix="tool=bash"),
            chunk(p, c, 4, 4, "middle of a long log", kind="tool", status="skipped"),
        ],
    )
    assert [x.chunk_seq for x in [*first, *second]] == [1, 2, 3]
    pending = [x.id for x in pg_db.list_pending_chunks(limit=10)]
    assert pending == [first[0].id, second[0].id]  # skipped chunks are never embedded
    assert pg_db.list_pending_chunks(limit=1)[0].source_refs[0].source_path == "/content"


def test_embedding_results_retry_until_three_attempts(pg_db, world):
    p, c = world["p"], world["c"]
    ok, flaky = pg_db.insert_chunks(None, [chunk(p, c, 1, 1, "a"), chunk(p, c, 2, 2, "b")])
    pg_db.set_chunk_embeddings(None, {ok.id: vec(1.0), flaky.id: None})
    for _ in range(2):
        assert [x.id for x in pg_db.list_pending_chunks(limit=10)] == [flaky.id]
        pg_db.set_chunk_embeddings(None, {flaky.id: None})
    assert pg_db.list_pending_chunks(limit=10) == []  # failed for good at the third attempt
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT id, embed_status, embed_attempt, embedding IS NOT NULL
               FROM project_memory.message_chunks WHERE id = ANY(%s) ORDER BY chunk_seq""",
            ([ok.id, flaky.id],),
        )
        assert cur.fetchall() == [(ok.id, "done", 1, True), (flaky.id, "failed", 3, False)]
    # A later result does not overwrite a done chunk.
    pg_db.set_chunk_embeddings(None, {ok.id: None})
    assert [x.id for x in pg_db.list_pending_chunks(limit=10)] == []


def test_search_sees_chunks_inside_an_episode_of_the_space(pg_db, world):
    p, c = world["p"], world["c"]
    inside_a, spans_a, inside_b = pg_db.insert_chunks(
        None,
        [
            chunk(p, c, 1, 2, "rollback plan"),
            chunk(p, c, 2, 3, "rollback window across Episodes"),
            chunk(p, c, 3, 4, "rollback result", prefix="tool=deploy"),
        ],
    )
    pg_db.set_chunk_embeddings(
        None, {inside_a.id: vec(1.0), spans_a.id: vec(1.0), inside_b.id: vec(0.9, 0.1)}
    )
    hits = pg_db.search_chunks_by_fulltext(None, [world["a"]], "rollback", top_k=10)
    # [2, 3] lies in no single Episode of space a: not visible there.
    assert [(h.chunk.id, h.space_id, h.episode_id) for h in hits] == [
        (inside_a.id, world["a"], f"{world['h']}_e1")
    ]
    assert isinstance(hits[0], ChunkHit) and hits[0].score > 0
    both = pg_db.search_chunks_by_embedding(None, [world["a"], world["b"]], vec(1.0), top_k=10)
    assert [h.chunk.id for h in both] == [inside_a.id, inside_b.id]
    assert both[0].score == pytest.approx(1.0)
    # The prefix is searchable too; another project's space sees nothing.
    assert [h.chunk.id for h in pg_db.search_chunks_by_fulltext(None, [world["b"]], "deploy")] == [
        inside_b.id
    ]
    assert pg_db.search_chunks_by_fulltext(None, [world["other"]], "rollback") == []
    assert pg_db.search_chunks_by_embedding(None, [], vec(1.0)) == []
    assert pg_db.search_chunks_by_fulltext(None, [world["a"]], "  ") == []


def test_deleting_messages_deletes_the_chunks_that_cover_them(pg_db, world):
    p, c = world["p"], world["c"]
    keep, covers = pg_db.insert_chunks(
        None, [chunk(p, c, 1, 1, "kept"), chunk(p, c, 2, 3, "covers m3")]
    )
    assert pg_db.delete_messages(None, p, c, ["m3"]) == 1
    with pg_db._tx() as cur:
        cur.execute(
            "SELECT id FROM project_memory.message_chunks WHERE conversation_key = %s", (c,)
        )
        assert [row[0] for row in cur.fetchall()] == [keep.id]
        cur.execute(
            "SELECT message_id FROM project_memory.messages WHERE conversation_key = %s "
            "ORDER BY message_seq",
            (c,),
        )
        assert [row[0] for row in cur.fetchall()] == ["m1", "m2", "m4"]
    assert covers.id not in [x.id for x in pg_db.list_pending_chunks(limit=10)]
