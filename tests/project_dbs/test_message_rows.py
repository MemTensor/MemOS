"""PostgreSQL-only: the messages rows — insert, pending vectors, visibility-scoped search,
turn search and deletion with the messages they hold."""

import uuid

from datetime import datetime, timezone

import pytest

from memos.project_dbs.item import Message, MessageRowHit
from tests.project_dbs.conftest import DIM


NOW = datetime(2026, 11, 19, 10, 0, tzinfo=timezone.utc)


def vec(*head: float) -> list[float]:
    return [*head, *([0.0] * (DIM - len(head)))]


def row(
    project,
    conversation,
    seq,
    content,
    *,
    turn=None,
    kind="dialog",
    prefix="",
    status="pending",
    message_id=None,
    start=0,
    end=None,
):
    return Message(
        id=f"row-{uuid.uuid4().hex}",
        project_id=project,
        conversation_key=conversation,
        message_id=message_id or f"m{seq}",
        message_seq=seq,
        turn_seq=turn if turn is not None else seq,
        role="tool" if kind == "tool" else "user",
        chunk_kind=kind,
        prefix=prefix,
        source_path="/content",
        source_start=start,
        source_end=len(content) if end is None else end,
        content=content,
        token_count=3,
        embed_status=status,
        chat_time=NOW,
        accept_time=NOW,
        task_id="t",
    )


@pytest.fixture
def world(pg_db):
    """Space a sees seqs 1-2 (e1) and 3 (e2), space b sees seqs 3-4 (e3); rows hold the text."""
    h = uuid.uuid4().hex[:8]
    ids = {"p": f"p_{h}", "a": f"{h}_a", "b": f"{h}_b", "other": f"{h}_o", "c": f"c_{h}", "h": h}
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.messages")  # the vector backfill reads all
        cur.execute(
            """INSERT INTO project_memory.spaces (id, project_id, space_name)
               VALUES (%s, %s, 'a'), (%s, %s, 'b'), (%s, %s, 'o')""",
            (ids["a"], ids["p"], ids["b"], ids["p"], ids["other"], f"other_{h}"),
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
    texts = {
        1: "rollback plan",
        2: "rollback window",
        3: "rollback result",
        4: "deploy result",
    }
    pg_db.insert_messages(
        None,
        [row(ids["p"], ids["c"], seq, text, turn=(seq + 1) // 2) for seq, text in texts.items()],
    )
    return ids


def test_insert_assigns_conversation_chunk_seqs_and_reads_only_pending(pg_db, world):
    p, c = world["p"], world["c"]
    first = pg_db.insert_messages(None, [row(p, c, 5, "error: connection refused")])
    second = pg_db.insert_messages(
        None,
        [
            row(p, c, 6, "a long log", kind="tool", prefix="tool=bash"),
            row(p, c, 7, "middle of a long log", kind="tool", status="skipped"),
        ],
    )
    assert [x.chunk_seq for x in [*first, *second]] == [5, 6, 7]
    pending = sorted(x.message_seq for x in pg_db.list_pending_message_vectors(limit=10))
    assert pending == [1, 2, 3, 4, 5, 6]  # skipped rows are never embedded
    assert pg_db.list_pending_message_vectors(limit=1)[0].source_path == "/content"


def test_row_vector_attempts_retry_until_three(pg_db, world):
    rows = [x for x in pg_db.list_pending_message_vectors(limit=10) if x.message_seq in (1, 2)]
    ok, flaky = rows
    pg_db.set_message_vectors(None, {ok.id: vec(1.0), flaky.id: None})
    pending = [x.id for x in pg_db.list_pending_message_vectors(limit=10)]
    assert flaky.id in pending and ok.id not in pending
    for _ in range(2):
        pg_db.set_message_vectors(None, {flaky.id: None})
    assert flaky.id not in [x.id for x in pg_db.list_pending_message_vectors(limit=10)]
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT id, embed_status, embed_attempt, embedding IS NOT NULL
               FROM project_memory.messages WHERE id = ANY(%s) ORDER BY chunk_seq""",
            ([ok.id, flaky.id],),
        )
        assert {tuple(x) for x in cur.fetchall()} == {
            (ok.id, "done", 1, True), (flaky.id, "failed", 3, False)}  # fmt: skip
    # A later result does not overwrite a done row.
    pg_db.set_message_vectors(None, {ok.id: None})
    assert ok.id not in [x.id for x in pg_db.list_pending_message_vectors(limit=10)]


def test_search_sees_rows_inside_an_episode_of_the_space(pg_db, world):
    hits = pg_db.search_message_rows_by_fulltext(None, [world["a"]], "rollback", top_k=10)
    # Rows 1 and 2 lie in e1; row 3 is in e2; row 4 is not in space a at all.
    assert [(h.row.message_seq, h.space_id, h.episode_id) for h in hits] == [
        (1, world["a"], f"{world['h']}_e1"),
        (2, world["a"], f"{world['h']}_e1"),
        (3, world["a"], f"{world['h']}_e2"),
    ]
    assert isinstance(hits[0], MessageRowHit) and hits[0].score > 0
    rows = {x.message_seq: x for x in pg_db.list_pending_message_vectors(limit=10)}
    pg_db.set_message_vectors(
        None, {rows[1].id: vec(1.0), rows[2].id: vec(0.9, 0.1), rows[4].id: vec(1.0)}
    )
    both = pg_db.search_message_rows_by_embedding(
        None, [world["a"], world["b"]], vec(1.0), top_k=10
    )
    assert [h.row.message_seq for h in both] == [1, 4, 2]
    assert both[0].score == pytest.approx(1.0)
    # Another project's space sees nothing; blank queries and no spaces return nothing.
    assert pg_db.search_message_rows_by_fulltext(None, [world["other"]], "rollback") == []
    assert pg_db.search_message_rows_by_embedding(None, [], vec(1.0)) == []
    assert pg_db.search_message_rows_by_fulltext(None, [world["a"]], "  ") == []


def test_turn_search_returns_one_hit_per_turn_seq(pg_db, world):
    rows = {x.message_seq: x for x in pg_db.list_pending_message_vectors(limit=10)}  # 1..4
    pg_db.set_turn_vectors(
        None,
        {
            (world["p"], world["c"], 1): vec(1.0),
            (world["p"], world["c"], 2): vec(0.9, 0.1),
        },
    )
    hits = pg_db.search_turns_by_embedding(None, [world["a"], world["b"]], vec(1.0), top_k=10)
    assert [h.row.turn_seq for h in hits] == [1, 2]
    assert hits[0].score == pytest.approx(1.0)
    assert [rows[seq].turn_seq for seq in (1, 2, 3)] == [1, 1, 2]  # one hit per turn


def test_deleting_messages_deletes_all_of_their_rows(pg_db, world):
    p, c = world["p"], world["c"]
    pg_db.insert_messages(
        None,
        [
            row(p, c, 3, "rollback result", start=0, end=8),
            row(p, c, 3, "result", start=9, end=15),  # a second fragment of the same message
        ],
    )
    assert pg_db.delete_messages(None, p, c, ["m3"]) == 1
    with pg_db._tx() as cur:
        cur.execute(
            "SELECT DISTINCT message_id FROM project_memory.messages WHERE conversation_key = %s "
            "ORDER BY message_id",
            (c,),
        )
        assert [row[0] for row in cur.fetchall()] == ["m1", "m2", "m4"]
    assert pg_db.delete_messages(None, p, c, []) == 0


def test_episode_messages_are_rebuilt_from_their_rows(pg_db, world):
    p, c, h = world["p"], world["c"], world["h"]
    pg_db.insert_messages(None, [row(p, c, 1, " plan", start=8, end=13, message_id="m1")])
    first, second = pg_db.list_episode_messages(f"{h}_e1")
    assert (first.message_id, first.content) == ("m1", "rollback plan")  # two rows, one text
    assert (second.message_id, second.content) == ("m2", "rollback window")
    assert [m.message_id for m in pg_db.list_episode_messages(f"{h}_e2")] == ["m3"]
    assert pg_db.list_episode_messages("ep_missing") == []
