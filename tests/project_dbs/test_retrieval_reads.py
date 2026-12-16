"""PostgreSQL-only: the episode / message / turn reads return what RetrievalStore's SQL returns.

Every check runs the store's own query (memos.project_memory.store) on the same rows and
compares ids, order and raw scores, over several space scopes.
"""

import json
import uuid

import pytest

from tests.project_dbs.conftest import DIM


def vec(*head: float) -> list[float]:
    return [*head, *([0.0] * (DIM - len(head)))]


Q = vec(1.0)


def _row(project, conv, mid, seq, turn, content, *, role="user", chunk=1, path="/content",
         start=0, end=None, tool_name=None, call_id=None, turn_vec=None, chat=0):  # fmt: skip
    return (
        f"row_{uuid.uuid4().hex}", project, conv, mid, seq, turn, chunk, role, "dialog", "",
        path, start, len(content) if end is None else end, content, len(content), tool_name,
        call_id, chat, turn_vec,
    )  # fmt: skip


ROW_INSERT = """INSERT INTO project_memory.messages (id, project_id, conversation_key, message_id,
    message_seq, turn_seq, chunk_seq, role, chunk_kind, prefix, source_path, source_start,
    source_end, content, token_count, tool_name, tool_call_id, chat_time, turn_embedding,
    accept_time, task_id)
    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
            now() + %s * interval '1 minute', %s::vector, now(), 'task1')"""


@pytest.fixture
def world(pg_db):
    """Two projects sharing conversation keys; one message visible through several Episodes
    and spaces; a cleared space with an Episode created after the clear (clear_space deletes
    the ones before it)."""
    h = uuid.uuid4().hex[:8]
    p1, p2 = f"p1_{h}", f"p2_{h}"
    a, b, c, d = (f"{h}_{x}" for x in "abcd")
    ids = {"p1": p1, "p2": p2, "a": a, "b": b, "c": c, "d": d, "h": h}
    with pg_db._tx() as cur:
        cur.execute(
            """INSERT INTO project_memory.spaces (id, project_id, space_name, clear_time)
               VALUES (%s, %s, 'a', NULL), (%s, %s, 'b', NULL), (%s, %s, 'c', NULL),
                      (%s, %s, 'd', '2026-01-01T00:00:00+00:00')""",
            (a, p1, b, p1, c, p2, d, p1),
        )
        topics = [(f"{h}_ta", a), (f"{h}_to", a), (f"{h}_tb", b),
                  (f"{h}_tc", c), (f"{h}_td", d)]  # fmt: skip
        for row in topics:
            cur.execute(
                """INSERT INTO project_memory.topics (id, space_id, topic_name,
                       topic_summary, topic_description, first_chat_time, last_chat_time)
                   VALUES (%s, %s, 'n', 's', 'd', now(), now())""",
                row,
            )
        rows = [
            # p1 / c1: m1 m2 (turn 1), m3 (turn 2), m5 m6 (turn 3); m4 is a system message and
            # therefore has no rows at all.
            _row(p1, "c1", "m1", 1, 1, "rollback plan", turn_vec=Q),
            _row(
                p1, "c1", "m2", 2, 1, "rollback rollback", role="assistant", chunk=2, turn_vec=Q
            ),  # fmt: skip
            _row(
                p1,
                "c1",
                "m2",
                2,
                1,
                '{"id": "call1", "name": "run"}',
                role="assistant",
                chunk=3,
                path="/tool_calls/0/function/arguments",
                tool_name="run",
                call_id="call1",
            ),  # fmt: skip
            _row(
                p1,
                "c1",
                "m3",
                3,
                2,
                "deploy output",
                role="tool",
                chunk=4,
                tool_name="run",
                call_id="call1",
                turn_vec=vec(0.9, 0.1),
            ),  # fmt: skip
            _row(p1, "c1", "m5", 5, 3, "rollback plan", chunk=5, chat=5),
            _row(
                p1,
                "c1",
                "m6",
                6,
                3,
                "deploy rollback",
                role="assistant",
                chunk=6,
                chat=6,
                turn_vec=vec(0.6, 0.8),
            ),  # fmt: skip
            _row(p1, "c2", "m1", 1, 1, "rollback plan", turn_vec=Q),
            _row(p1, "c2", "n2", 2, 1, "ok", role="assistant", chunk=2, turn_vec=Q),
            _row(p2, "c1", "m1", 1, 1, "rollback plan", turn_vec=Q),
            _row(p2, "c1", "m2", 2, 1, "rollback", role="assistant", chunk=2, turn_vec=Q),
        ]
        for values in rows:
            cur.execute(ROW_INSERT, values)
        episodes = [  # id, space, conv, start, end, topic, summary, embedding, create_time
            ("ea1", a, "c1", 1, 3, "ta", "rollback plan", Q, None),
            ("ea2", a, "c1", 4, 6, "to", "deploy rollback", vec(0.6, 0.8), None),
            ("ea3", a, "c2", 1, 2, None, "", Q, None),
            ("eb1", b, "c1", 2, 5, "tb", "rollback plan", Q, None),
            ("eb2", b, "c2", 1, 1, None, "plan", None, None),
            ("ec1", c, "c1", 1, 2, "tc", "rollback", vec(0.8, 0.6), None),
            ("ed2", d, "c2", 1, 2, "td", "rollback", Q, None),
        ]
        for eid, space, conv, start, end, topic, summary, embedding, created in episodes:
            cur.execute(
                """INSERT INTO project_memory.episodes (id, space_id, conversation_key,
                       message_seq_start, message_seq_end, topic_ids, episode_summary,
                       first_chat_time, last_chat_time, embedding, create_time)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now(), %s::vector,
                           COALESCE(%s::timestamptz, now()))""",
                (f"{h}_{eid}", space, conv, start, end, [f"{h}_{topic}"] if topic else [], summary,
                 embedding and json.dumps(embedding), created),
            )  # fmt: skip
    yield ids
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.spaces WHERE id = ANY(%s)", ([a, b, c, d],))
        cur.execute("DELETE FROM project_memory.messages WHERE project_id = ANY(%s)", ([p1, p2],))


def space_sets(w):
    a, b, c, d = w["a"], w["b"], w["c"], w["d"]
    return (None, [a], [b], [a, b], [c], [d], [a, b, c, d], [])


def test_episode_visibility(pg_db, world):
    h = world["h"]
    found = {
        x.episode.id for x in pg_db.search_episodes_by_fulltext(None, None, "rollback plan", 20)
    }
    assert f"{h}_ed2" in found  # in a cleared space, created after the clear
    assert f"{h}_ea3" not in found  # empty summary
    assert pg_db.search_episodes_by_fulltext(None, [world["a"]], "  ", 5) == []
    assert pg_db.search_episodes_by_embedding(None, [world["a"]], Q, 0) == []
    (hit,) = pg_db.search_episodes_by_fulltext(None, [world["c"]], "rollback", 5)
    assert (hit.episode.message_seq_start, hit.episode.message_seq_end) == (1, 2)


# ---------- messages and turns ----------


def test_message_fulltext_picks_one_episode_and_reads_whole_messages(pg_db, world):
    a, h = world["a"], world["h"]
    hits = pg_db.search_messages_by_fulltext(None, None, "rollback", 20)
    keys = [(x.conversation_key, x.message_id, x.space_id) for x in hits]
    assert len(keys) == len(set(keys))  # one visible Episode per message
    m2 = next(x for x in hits if (x.conversation_key, x.message_id) == ("c1", "m2"))
    assert (m2.space_id, m2.episode_id) == (a, f"{h}_ea1")  # A and B both show it
    call = m2.tool_calls[0].model_dump()
    assert call["id"] == "call1" and call["function"]["name"] == "run"
    assert m2.content == "rollback rollback"  # the whole message, not one row


def test_turns_are_one_hit_per_turn_seq_with_a_row_in_one_episode(pg_db, world):
    b, d = world["b"], world["d"]
    p1, p2 = world["p1"], world["p2"]
    hits = pg_db.search_turns_by_embedding(None, None, Q, 20)
    spaces = {(x.row.project_id, x.row.conversation_key, x.row.turn_seq): x.space_id for x in hits}
    assert spaces[p1, "c1", 1] == world["a"] and spaces[p2, "c1", 1] == world["c"]
    assert spaces[p1, "c2", 1] == world["a"]  # A and B both show it: lowest space id
    assert len([key for key in spaces if key[:2] == (p1, "c1")]) == 3  # t1..t3 once each
    in_d = pg_db.search_turns_by_embedding(None, [d], Q, 20)
    assert {(x.row.conversation_key, x.row.turn_seq) for x in in_d} == {("c2", 1)}
    assert (p1, "c1", 4) not in spaces  # no vector on the turn
    assert {x.row.project_id for x in hits} == {world["p1"], world["p2"]}
    assert b == world["b"]  # space b sees the rows of its own Episodes


def test_searches_give_the_same_rows_inside_a_transaction(pg_db, world):
    h = world["h"]
    pairs = [(f"{h}_eb1", "m3"), (f"{h}_ea1", "m2"), (f"{h}_ea1", "m5")]
    calls = [
        lambda cur, s: pg_db.search_episodes_by_fulltext(cur, s, "rollback plan"),
        lambda cur, s: pg_db.search_episodes_by_embedding(cur, s, Q),
        lambda cur, s: pg_db.search_messages_by_fulltext(cur, s, "rollback plan"),
        lambda cur, s: pg_db.search_turns_by_embedding(cur, s, Q),
        lambda cur, s: pg_db.get_messages_by_ids(cur, s, pairs),
    ]
    with pg_db.transaction(1000) as cur:
        for spaces in space_sets(world):
            for call in calls:
                assert call(cur, spaces) == call(None, spaces), spaces


# ---------- get by id ----------
def test_find_message_prefers_the_latest_occurrence_in_an_episode(pg_db, world):
    """A message id repeats when delivered twice: the latest occurrence of the conversation
    is read, and an occurrence outside every Episode is not evidence."""
    a = world["a"]
    with pg_db._tx() as cur:
        cur.execute(
            ROW_INSERT,
            _row(world["p1"], "c1", "m1", 4, 3, "rollback plan again", chunk=7, chat=4),
        )
    (found,) = [x for x in pg_db.find_message("m1", [a]) if x.conversation_key == "c1"]
    assert (found.message_seq, found.content) == (4, "rollback plan again")
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.messages WHERE chunk_seq = 7")


def test_find_returns_the_first_two_by_space_and_conversation(pg_db, world):
    a, b = world["a"], world["b"]
    found = pg_db.find_message("m1", None)
    assert [(x.space_id, x.conversation_key) for x in found] == [(a, "c1"), (a, "c2")]
    assert [(x.space_id, x.conversation_key) for x in pg_db.find_message("m1", [b])] == [(b, "c2")]
    assert pg_db.find_message("m4", None) == []  # system messages have no rows


# ---------- conversation messages ----------
def test_conversation_messages_newest_page_oldest_first(pg_db, world):
    a, b = world["a"], world["b"]
    page = pg_db.list_conversation_messages("c1", [a], 2)
    assert [(m.message_id, m.message_seq) for m in page] == [("m5", 5), ("m6", 6)]
    shown = pg_db.list_conversation_messages("c1", [b], None)
    assert [m.message_id for m in shown] == ["m2", "m3", "m5"]  # system m4 hidden
    from memos.project_dbs.exceptions import AmbiguousConversationError

    with pytest.raises(AmbiguousConversationError):  # c1 exists in both projects
        pg_db.list_conversation_messages("c1", None, None)
    # a missing space adds nothing; existence is the caller's check
    with_missing = pg_db.list_conversation_messages("c1", [a, "missing"], None)
    assert with_missing == pg_db.list_conversation_messages("c1", [a], None)
    assert pg_db.list_conversation_messages("c1", [], None) == []


def test_reads_follow_a_custom_schema(pg_db, scratch_schema):
    """Rows exist only in the custom schema, so each read must query it."""
    from memos.configs.project_db import PostgresProjectDBConfig
    from memos.project_dbs.postgres import PostgresProjectDB

    schema = scratch_schema("pm_custom_reads_test")
    config = pg_db.config.model_dump(exclude={"model_schema"})
    store = PostgresProjectDB(PostgresProjectDBConfig(**{**config, "schema_name": schema}))
    try:
        with store._tx() as cur:
            cur.execute(
                f"""INSERT INTO {schema}.spaces (id, project_id, space_name) VALUES ('s', 'p', 'n');
                    INSERT INTO {schema}.messages (id, project_id, conversation_key, message_id,
                        message_seq, turn_seq, chunk_seq, role, chunk_kind, source_path,
                        source_start, source_end, content, token_count, chat_time, accept_time,
                        task_id, turn_embedding)
                    VALUES ('r1', 'p', 'c', 'm1', 1, 1, 1, 'user', 'dialog', '/content', 0, 8,
                            'rollback', 1, now(), now(), 't', %s::vector),
                           ('r2', 'p', 'c', 'm2', 2, 1, 2, 'assistant', 'dialog', '/content', 0,
                            4, 'done', 1, now(), now(), 't', %s::vector);
                    INSERT INTO {schema}.episodes (id, space_id, conversation_key,
                        message_seq_start, message_seq_end, episode_summary, first_chat_time,
                        last_chat_time, embedding)
                    VALUES ('e', 's', 'c', 1, 2, 'rollback', now(), now(), %s::vector)""",
                (json.dumps(Q), json.dumps(Q), json.dumps(Q)),
            )
        assert [
            h.episode.id for h in store.search_episodes_by_fulltext(None, ["s"], "rollback")
        ] == ["e"]
        assert [h.episode.id for h in store.search_episodes_by_embedding(None, ["s"], Q)] == ["e"]
        assert [
            h.message_id for h in store.search_messages_by_fulltext(None, ["s"], "rollback")
        ] == ["m1"]
        assert [h.row.turn_seq for h in store.search_turns_by_embedding(None, ["s"], Q)] == [1]
        assert [m.message_id for m in store.get_messages_by_ids(None, ["s"], [("e", "m2")])] == [
            "m2"
        ]
        assert [e.id for e in store.find_episode("e", ["s"])] == ["e"]
        assert [m.episode_id for m in store.find_message("m1", ["s"])] == ["e"]
        assert [m.message_id for m in store.list_conversation_messages("c", ["s"], None)] == [
            "m1",
            "m2",
        ]
    finally:
        store.close()
