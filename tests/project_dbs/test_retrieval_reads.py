"""PostgreSQL-only: the episode / message / Turn reads return what RetrievalStore's SQL returns.

Every check runs the store's own query (memos.project_memory.store) on the same rows and
compares ids, order and raw scores, over several space / domain scopes.
"""

import json
import uuid

import pytest

from memos.project_dbs.exceptions import AmbiguousConversationError
from tests.project_dbs.conftest import DIM


def vec(*head: float) -> list[float]:
    return [*head, *([0.0] * (DIM - len(head)))]


Q = vec(1.0)
Q2 = vec(0.0, 1.0)


@pytest.fixture
def world(pg_db):
    """Two projects sharing conversation keys; one message visible through several Episodes
    and spaces; a cleared space with an Episode before and one after the clear."""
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
        domains = [(f"{a}_dev", a, "dev"), (f"{a}_ops", a, "ops"), (f"{b}_dev", b, "dev"),
                   (f"{c}_dev", c, "dev"), (f"{d}_dev", d, "dev")]  # fmt: skip
        for row in domains:
            cur.execute(
                "INSERT INTO project_memory.domains (id, space_id, domain) VALUES (%s, %s, %s)",
                row,
            )
        topics = [(f"{h}_ta", a, f"{a}_dev"), (f"{h}_to", a, f"{a}_ops"),
                  (f"{h}_tb", b, f"{b}_dev"), (f"{h}_tc", c, f"{c}_dev"),
                  (f"{h}_td", d, f"{d}_dev")]  # fmt: skip
        for row in topics:
            cur.execute(
                """INSERT INTO project_memory.topics (id, space_id, domain_id, topic_name,
                       topic_summary, topic_description, first_chat_time, last_chat_time)
                   VALUES (%s, %s, %s, 'n', 's', 'd', now(), now())""",
                row,
            )
        calls = json.dumps([{"id": "call1", "name": "run"}])
        messages = [
            (p1, "c1", "m1", 1, "user", "rollback plan", None, None),
            (p1, "c1", "m2", 2, "assistant", "rollback rollback", calls, None),
            (p1, "c1", "m3", 3, "tool", "deploy output", None, "call1"),
            (p1, "c1", "m4", 4, "system", "rollback system", None, None),
            (p1, "c1", "m5", 5, "user", "rollback plan", None, None),
            (p1, "c1", "m6", 6, "assistant", "deploy rollback", None, None),
            (p1, "c2", "m1", 1, "user", "rollback plan", None, None),
            (p1, "c2", "n2", 2, "assistant", "ok", None, None),
            (p2, "c1", "m1", 1, "user", "rollback plan", None, None),
            (p2, "c1", "m2", 2, "assistant", "rollback", None, None),
        ]
        for project, conv, mid, seq, role, content, tool_calls, call_id in messages:
            cur.execute(
                """INSERT INTO project_memory.messages (project_id, conversation_key,
                       message_id, msg_seq, role, role_id, role_name, agent_id, content,
                       tool_calls, tool_call_id, chat_time, accept_time, task_id, content_sha256)
                   VALUES (%s, %s, %s, %s, %s, 'alice', 'Alice', 'codex', %s, %s::jsonb, %s,
                           now() + %s * interval '1 minute', now(), 'task1', 'sha')""",
                (project, conv, mid, seq, role, content, tool_calls, call_id, seq),
            )
        episodes = [  # id, space, conv, start, end, topic, summary, embedding, create_time
            ("ea1", a, "c1", 1, 3, "ta", "rollback plan", Q, None),
            ("ea2", a, "c1", 4, 6, "to", "deploy rollback", vec(0.6, 0.8), None),
            ("ea3", a, "c2", 1, 2, None, "", Q, None),
            ("eb1", b, "c1", 2, 5, "tb", "rollback plan", Q, None),
            ("eb2", b, "c2", 1, 1, None, "plan", None, None),
            ("ec1", c, "c1", 1, 2, "tc", "rollback", vec(0.8, 0.6), None),
            ("ed1", d, "c1", 1, 6, "td", "rollback plan", Q, "2025-12-01T00:00:00+00:00"),
            ("ed2", d, "c2", 1, 2, "td", "rollback", Q, None),
        ]
        for eid, space, conv, start, end, topic, summary, embedding, created in episodes:
            cur.execute(
                """INSERT INTO project_memory.episodes (id, space_id, conversation_key,
                       message_seq_start, message_seq_end, topic_id, episode_summary,
                       first_chat_time, last_chat_time, embedding, create_time)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, now(), now(), %s::vector,
                           COALESCE(%s::timestamptz, now()))""",
                (f"{h}_{eid}", space, conv, start, end, topic and f"{h}_{topic}", summary,
                 embedding and json.dumps(embedding), created),
            )  # fmt: skip
        turns = [
            (p1, "c1", "u1", ["m1", "m2"], "rollback plan rollback", Q),
            (p1, "c1", "u2", ["m3", "m4"], "deploy output", vec(0.9, 0.1)),
            (p1, "c1", "u3", ["m5", "m6"], "deploy rollback", vec(0.6, 0.8)),
            (p1, "c1", "u4", ["m2", "m3", "m5"], "rollback", Q),
            (p1, "c2", "v1", ["m1", "n2"], "rollback plan ok", Q),
            (p2, "c1", "w1", ["m1", "m2"], "rollback plan", Q),
            (p1, "c1", "u5", ["m1"], "no vector", None),
        ]
        for project, conv, tid, msg_ids, content, embedding in turns:
            cur.execute(
                """INSERT INTO project_memory.turns (project_id, conversation_key, turn_id,
                       msg_ids, content, embedding) VALUES (%s, %s, %s, %s, %s, %s::vector)""",
                (project, conv, tid, msg_ids, content, embedding and json.dumps(embedding)),
            )
    yield ids
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.spaces WHERE id = ANY(%s)", ([a, b, c, d],))
        for table in ("messages", "turns"):
            cur.execute(
                f"DELETE FROM project_memory.{table} WHERE project_id = ANY(%s)", ([p1, p2],)
            )


def space_sets(w):
    a, b, c, d = w["a"], w["b"], w["c"], w["d"]
    return (None, [a], [b], [a, b], [c], [d], [a, b, c, d], [])


def scopes(w):
    for spaces in space_sets(w):
        for domains in (None, ["dev"], ["ops"]):
            yield spaces, domains


def store_params(spaces, domains, query="", vector=None, k=10):
    return {
        "tenant": None,
        "spaces": spaces,
        "domains": list(domains or []),
        "k": k,
        "query": query,
        "session": None,
        "config": "project_memory.zh",
        "vector": None if vector is None else json.dumps(vector),
    }


def store_ranked(pg_db, fields, source, where, params, alias, semantic=False):
    from memos.project_memory.store import RetrievalStore, _ranked

    with RetrievalStore(pg_db.pool).cursor() as cur:
        return _ranked(cur, fields, source, where, params, alias, semantic=semantic)


def message_key(row_or_hit) -> tuple:
    """The fields RetrievalStore selects for a message, from a store row or a model."""
    if isinstance(row_or_hit, dict):
        r = row_or_hit
        return (r["id"], r["message_id"], r["conversation_id"], r["space_id"], r["episode_id"],
                r["topic_id"], r["content"], r["role"], r["role_id"], r["role_name"],
                r["agent_id"], r["tool_calls"], r["tool_call_id"], r["chat_time"],
                r["source_task_id"])  # fmt: skip
    m = row_or_hit
    tool_calls = None if m.tool_calls is None else [c.model_dump() for c in m.tool_calls]
    return (m.message_id, m.message_id, m.conversation_key, m.space_id, m.episode_id,
            m.topic_id, m.content, m.role, m.role_id, m.role_name, m.agent_id, tool_calls,
            m.tool_call_id, m.chat_time, m.task_id)  # fmt: skip


# ---------- episodes ----------
@pytest.mark.parametrize("query", ["rollback", "rollback plan", "plan nothing"])
def test_episode_fulltext_matches_the_store(pg_db, world, query):
    from memos.project_memory.store import EPISODE_COLS, EPISODES, TRACE_SCOPE

    checked = 0
    for spaces, domains in scopes(world):
        for k in (1, 3, 10):
            expected = store_ranked(
                pg_db,
                EPISODE_COLS + ", e.episode_summary AS content",
                EPISODES,
                TRACE_SCOPE + " AND e.episode_summary <> ''",
                store_params(spaces, domains, query, k=k),
                "e",
            )
            hits = pg_db.search_episodes_by_fulltext(spaces, query, domains, k)
            got = [(h.episode.id, h.episode.space_id, h.episode.conversation_key,
                    h.episode.topic_id, h.episode.episode_summary, h.score) for h in hits]  # fmt: skip
            want = [(r["id"], r["space_id"], r["conversation_id"], r["topic_id"], r["content"],
                     r["measure"]) for r in expected]  # fmt: skip
            assert got == want, (spaces, domains, k)
            checked += bool(want)
    assert checked  # the fixture does produce matches


def test_episode_embedding_matches_the_store_without_threshold(pg_db, world):
    from memos.project_memory.store import EPISODE_COLS, EPISODES, TRACE_SCOPE

    low = 0
    for vector in (Q, Q2):
        for spaces, domains in scopes(world):
            expected = store_ranked(
                pg_db,
                EPISODE_COLS + ", e.episode_summary AS content",
                EPISODES,
                TRACE_SCOPE + " AND e.episode_summary <> ''",
                store_params(spaces, domains, vector=vector, k=4),
                "e",
                semantic=True,
            )
            hits = pg_db.search_episodes_by_embedding(spaces, vector, domains, 4)
            got = [(h.episode.id, h.episode.space_id, h.score) for h in hits]
            want = [(r["id"], r["space_id"], 1 - r["measure"]) for r in expected]
            assert got == want, (vector, spaces, domains)
            low += sum(score < 0.35 for _, _, score in got)
    assert low  # the 0.35 threshold is the caller's


def test_episode_visibility(pg_db, world):
    h = world["h"]
    found = {
        x.episode.id for x in pg_db.search_episodes_by_fulltext(None, "rollback plan", None, 20)
    }
    assert f"{h}_ed1" not in found and f"{h}_ed2" in found  # created before / after the clear
    assert f"{h}_ea3" not in found  # empty summary
    ops = pg_db.search_episodes_by_fulltext(None, "rollback", ["ops"], 20)
    assert [x.episode.id for x in ops] == [f"{h}_ea2"]  # domain of the Episode's topic
    assert pg_db.search_episodes_by_fulltext([world["a"]], "  ", None, 5) == []
    assert pg_db.search_episodes_by_embedding([world["a"]], Q, None, 0) == []
    (hit,) = pg_db.search_episodes_by_fulltext([world["c"]], "rollback", None, 5)
    assert (hit.episode.message_seq_start, hit.episode.message_seq_end) == (1, 2)


# ---------- messages and Turns ----------
@pytest.mark.parametrize("query", ["rollback", "rollback plan", "deploy"])
def test_message_fulltext_matches_the_store(pg_db, world, query):
    from memos.project_memory.store import MESSAGE_COLS, _evidence_source

    for spaces, domains in scopes(world):
        for k in (2, 10):
            expected = store_ranked(
                pg_db,
                MESSAGE_COLS,
                _evidence_source("message"),
                "m.role<>'system'",
                store_params(spaces, domains, query, k=k),
                "m",
            )
            hits = pg_db.search_messages_by_fulltext(spaces, query, domains, k)
            got = [(*message_key(x), x.score) for x in hits]
            want = [(*message_key(r), r["measure"]) for r in expected]
            assert got == want, (spaces, domains, k)


def test_message_fulltext_picks_one_episode_and_hides_system(pg_db, world):
    a, h = world["a"], world["h"]
    hits = pg_db.search_messages_by_fulltext(None, "rollback", None, 20)
    assert all(x.role != "system" for x in hits)
    keys = [(x.conversation_key, x.message_id, x.space_id) for x in hits]
    assert len(keys) == len(set(keys))  # one visible Episode per message
    m2 = next(x for x in hits if (x.conversation_key, x.message_id) == ("c1", "m2"))
    assert (m2.space_id, m2.episode_id) == (a, f"{h}_ea1")  # A and B both show it
    assert m2.tool_calls[0].model_dump() == {"id": "call1", "name": "run"}


def test_turn_embedding_matches_the_store_without_threshold(pg_db, world):
    from memos.project_memory.store import TURN_COLS, _evidence_source

    for vector in (Q, Q2):
        for spaces, domains in scopes(world):
            for k in (1, 10):
                expected = store_ranked(
                    pg_db,
                    TURN_COLS,
                    _evidence_source("turn"),
                    "TRUE",
                    store_params(spaces, domains, vector=vector, k=k),
                    "u",
                    semantic=True,
                )
                hits = pg_db.search_turns_by_embedding(spaces, vector, domains, k)
                got = [(x.turn.turn_id, x.turn.conversation_key, x.turn.msg_ids, x.space_id,
                        x.episode_id, x.topic_id, x.turn.content, x.score) for x in hits]  # fmt: skip
                want = [(r["id"], r["conversation_id"], r["message_ids"], r["space_id"],
                         r["episode_id"], r["topic_id"], r["content"], 1 - r["measure"])
                        for r in expected]  # fmt: skip
                assert got == want, (vector, spaces, domains, k)


def test_turns_need_both_ends_in_one_episode(pg_db, world):
    b, d = world["b"], world["d"]
    hits = pg_db.search_turns_by_embedding(None, Q, None, 20)
    spaces = {x.turn.turn_id: x.space_id for x in hits}
    assert spaces["u4"] == b  # seq 2..5 only fits B's Episode
    assert spaces["u1"] == world["a"] and spaces["w1"] == world["c"]
    assert spaces["v1"] == world["a"]  # A and D both show it: lowest space id
    assert {x.turn.turn_id for x in pg_db.search_turns_by_embedding([d], Q, None, 20)} == {"v1"}
    assert "u5" not in spaces  # no vector
    assert {x.turn.project_id for x in hits} == {world["p1"], world["p2"]}


def test_get_messages_by_ids_matches_the_store_back_fill(pg_db, world):
    from memos.project_memory.store import (
        EPISODES,
        MESSAGE_COLS,
        MESSAGES,
        TRACE_SCOPE,
        RetrievalStore,
    )

    h = world["h"]
    pairs = [(f"{h}_eb1", "m3"), (f"{h}_ea1", "m2"), (f"{h}_ea2", "m4"), (f"{h}_eb1", "m9"),
             (f"{h}_ea1", "m5"), (f"{h}_ed1", "m1"), (f"{h}_ec1", "m1"), (f"{h}_ea3", "m1")]  # fmt: skip
    sql = f"""SELECT {MESSAGE_COLS} {EPISODES}{MESSAGES}
              JOIN unnest(%(episodes)s::text[],%(ids)s::text[]) AS hit(eid,mid)
                ON hit.eid=e.id AND hit.mid=m.message_id
              WHERE {TRACE_SCOPE} AND m.role<>'system'"""
    for spaces, domains in scopes(world):
        params = {**store_params(spaces, domains), "episodes": [p[0] for p in pairs],
                  "ids": [p[1] for p in pairs]}  # fmt: skip
        with RetrievalStore(pg_db.pool).cursor() as cur:
            cur.execute(sql, params)
            expected = [message_key(r) for r in cur.fetchall()]
        got = [message_key(x) for x in pg_db.get_messages_by_ids(spaces, domains, pairs)]
        assert sorted(got, key=repr) == sorted(expected, key=repr), (spaces, domains)
        order = [(x[4], x[0]) for x in got]  # the result follows the order of the pairs
        assert order == [p for p in pairs if p in order]
    assert pg_db.get_messages_by_ids(None, None, []) == []


# ---------- get by id ----------
def _store_get(pg_db, spaces, domains, kind, memory_id, conversation):
    from memos.project_memory.store import AmbiguousMemoryError, RetrievalStore

    params = {**store_params(spaces, domains), "id": memory_id, "kind": kind,
              "conversation": conversation}  # fmt: skip
    store = RetrievalStore(pg_db.pool)
    with store.cursor() as cur:
        try:
            return store._get_evidence(cur, params, False)
        except AmbiguousMemoryError:
            return "ambiguous"


@pytest.mark.parametrize(
    ("kind", "memory_id"),
    [("episode", "ea1"), ("episode", "ea3"), ("episode", "ed1"), ("episode", "ed2"),
     ("message", "m1"), ("message", "m2"), ("message", "m4"), ("message", "n2"),
     ("turn", "u1"), ("turn", "u2"), ("turn", "v1"), ("turn", "w1"), ("turn", "missing")],
)  # fmt: skip
def test_find_matches_the_store_get(pg_db, world, kind, memory_id):
    h = world["h"]
    if kind == "episode":
        memory_id = f"{h}_{memory_id}"
    finder = {"episode": pg_db.find_episode, "message": pg_db.find_message,
              "turn": pg_db.find_turn}[kind]  # fmt: skip
    # get/memory/{id} never narrows by domain
    for spaces, domains in ((s, None) for s in space_sets(world)):
        for conversation in (None, "c1", "c2"):
            expected = _store_get(pg_db, spaces, domains, kind, memory_id, conversation)
            found = finder(memory_id, spaces, conversation)
            assert len(found) <= 2
            if expected is None:
                assert found == [], (spaces, domains, conversation)
                continue
            if expected == "ambiguous":
                assert len(found) == 2, (spaces, domains, conversation)
                continue
            (one,) = found
            if kind == "episode":
                got = (
                    one.id,
                    one.space_id,
                    one.conversation_key,
                    one.topic_id,
                    one.episode_summary,
                )
                want = (expected["id"], expected["space_id"], expected["conversation_id"],
                        expected["topic_id"], expected["content"])  # fmt: skip
            elif kind == "message":
                got, want = message_key(one), message_key(expected)
            else:
                got = (one.turn.turn_id, one.turn.conversation_key, one.turn.msg_ids,
                       one.space_id, one.episode_id, one.topic_id, one.turn.content)  # fmt: skip
                want = (expected["id"], expected["conversation_id"], expected["message_ids"],
                        expected["space_id"], expected["episode_id"], expected["topic_id"],
                        expected["content"])  # fmt: skip
            assert got == want, (spaces, domains, conversation)


def test_find_turn_out_of_order_takes_one_episode_per_conversation(pg_db, world):
    """A Turn whose msg_ids run backwards lies in both Episodes of space a / c1."""
    a, b, h = world["a"], world["b"], world["h"]
    with pg_db._tx() as cur:
        cur.execute(
            """INSERT INTO project_memory.turns (project_id, conversation_key, turn_id, msg_ids,
                   content) VALUES (%s, 'c1', 'urev', '{m5,m2}', 'reversed')""",
            (world["p1"],),
        )
    for spaces in ([a], [a, b], None):
        expected = _store_get(pg_db, spaces, None, "turn", "urev", None)
        found = pg_db.find_turn("urev", spaces)
        if expected == "ambiguous":
            assert len({(x.space_id, x.turn.conversation_key) for x in found}) == 2
            continue
        (one,) = found
        assert (one.space_id, one.episode_id) == (expected["space_id"], expected["episode_id"])
    assert pg_db.find_turn("urev", [a])[0].episode_id == f"{h}_ea1"


def test_find_returns_the_first_two_by_space_and_conversation(pg_db, world):
    a, b = world["a"], world["b"]
    found = pg_db.find_message("m1", None)
    assert [(x.space_id, x.conversation_key) for x in found] == [(a, "c1"), (a, "c2")]
    assert [(x.space_id, x.conversation_key) for x in pg_db.find_message("m1", [b])] == [(b, "c2")]
    assert pg_db.find_message("m4", None) == []  # system messages are not evidence


# ---------- conversation messages ----------
def _store_messages(pg_db, spaces, domains, conversation, limit):
    from memos.project_memory.store import (
        AmbiguousMemoryError,
        MissingSpaceError,
        RetrievalStore,
        Scope,
    )

    scope = Scope(None, None if spaces is None else tuple(spaces), tuple(domains or ()))
    try:
        return RetrievalStore(pg_db.pool).messages(scope, conversation, limit)
    except MissingSpaceError:
        if "missing" not in (spaces or ()):
            raise
        # The store checked the spaces; storage leaves that to its caller.
        existing = [s for s in spaces if s != "missing"]
        return _store_messages(pg_db, existing, domains, conversation, limit)
    except AmbiguousMemoryError:
        return AmbiguousConversationError


def _projected(messages) -> list[dict]:
    """The store's output shape: its columns without msg_seq, None values dropped."""
    out = []
    for m in messages:
        data = m.model_dump(exclude={"msg_seq"})
        out.append({k: v for k, v in data.items() if v is not None})
    return out


def test_conversation_messages_match_the_store(pg_db, world):
    w = world
    # get/message never narrows by domain
    extra = [[w["a"], "missing"], [w["a"], w["c"]]]
    for spaces, domains in ((s, None) for s in [*space_sets(w), *extra]):
        for conversation in ("c1", "c2", "nope"):
            for limit in (None, 2, 50):
                expected = _store_messages(pg_db, spaces, domains, conversation, limit)
                if isinstance(expected, type):
                    with pytest.raises(expected):
                        pg_db.list_conversation_messages(conversation, spaces, limit)
                    continue
                got = pg_db.list_conversation_messages(conversation, spaces, limit)
                assert _projected(got) == expected, (spaces, domains, conversation, limit)


def test_conversation_messages_newest_page_oldest_first(pg_db, world):
    a, b = world["a"], world["b"]
    page = pg_db.list_conversation_messages("c1", [a], 2)
    assert [(m.message_id, m.msg_seq) for m in page] == [("m5", 5), ("m6", 6)]
    shown = pg_db.list_conversation_messages("c1", [b], None)
    assert [m.message_id for m in shown] == ["m2", "m3", "m5"]  # system m4 hidden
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
                    INSERT INTO {schema}.messages (project_id, conversation_key, message_id,
                        msg_seq, role, content, chat_time, accept_time, task_id, content_sha256)
                    VALUES ('p', 'c', 'm1', 1, 'user', 'rollback', now(), now(), 't', 'h'),
                           ('p', 'c', 'm2', 2, 'assistant', 'done', now(), now(), 't', 'h');
                    INSERT INTO {schema}.episodes (id, space_id, conversation_key,
                        message_seq_start, message_seq_end, episode_summary, first_chat_time,
                        last_chat_time, embedding)
                    VALUES ('e', 's', 'c', 1, 2, 'rollback', now(), now(), %s::vector);
                    INSERT INTO {schema}.turns (project_id, conversation_key, turn_id, msg_ids,
                        content, embedding) VALUES ('p', 'c', 'u', '{{m1,m2}}', 'x', %s::vector)""",
                (json.dumps(Q), json.dumps(Q)),
            )
        assert [h.episode.id for h in store.search_episodes_by_fulltext(["s"], "rollback")] == ["e"]
        assert [h.episode.id for h in store.search_episodes_by_embedding(["s"], Q)] == ["e"]
        assert [h.message_id for h in store.search_messages_by_fulltext(["s"], "rollback")] == [
            "m1"
        ]
        assert [h.turn.turn_id for h in store.search_turns_by_embedding(["s"], Q)] == ["u"]
        assert [m.message_id for m in store.get_messages_by_ids(["s"], None, [("e", "m2")])] == [
            "m2"
        ]
        assert [e.id for e in store.find_episode("e", ["s"])] == ["e"]
        assert [m.episode_id for m in store.find_message("m1", ["s"])] == ["e"]
        assert [t.space_id for t in store.find_turn("u", ["s"])] == ["s"]
        assert [m.message_id for m in store.list_conversation_messages("c", ["s"], None)] == [
            "m1",
            "m2",
        ]
    finally:
        store.close()
