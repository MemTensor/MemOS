"""PostgreSQL-only checks of search_entries_by_embedding / _fulltext."""

from datetime import datetime, timedelta, timezone

import pytest

from memos.project_dbs.item import (
    ConflictCard,
    Decision,
    DecisionCard,
    Domain,
    EntryStatus,
    Experience,
    Timeline,
    TimeRange,
    TopicChangeSet,
    TopicCreate,
    TopicFilter,
)
from tests.project_dbs.conftest import DIM


NOW = datetime.now(timezone.utc)
CARD = {"task_intent": "rollback", "problem": "p", "principle": "q"}


def vec(*head: float) -> list[float]:
    return [*head, *([0.0] * (DIM - len(head)))]


Q = vec(1.0)  # the query vector


@pytest.fixture
def world(pg_db):
    """Three topics in one space plus a foreign space with a perfect match."""
    domains = [Domain(domain="dev"), Domain(domain="ops")]
    space, _ = pg_db.create_space("search-entries", "s", domains=domains)
    other, _ = pg_db.create_space("search-entries", "o", domains=domains)

    def create(space_id, name, entries, domain="dev", updated=NOW):
        (result,) = pg_db.apply_changes(
            None,
            TopicChangeSet(
                space_id=space_id,
                accept_time=NOW,
                creates=[
                    TopicCreate(
                        domain=domain,
                        topic_name=name,
                        topic_summary="s",
                        topic_description="d",
                        first_chat_time=NOW,
                        last_chat_time=NOW,
                        entries=entries,
                    )
                ],
            ),
        )
        if updated != NOW:  # filters compare the topic conversation time
            with pg_db._tx() as cur:
                cur.execute(
                    "UPDATE project_memory.topics SET last_chat_time = %s WHERE id = %s",
                    (updated, result.topic_id),
                )
        return result.topic_id

    def decision(content, embedding, **kw):
        return Decision(content=content, chat_time=NOW, user_ids=[], embedding=embedding, **kw)

    a = create(
        space.id,
        "a",
        [
            decision(
                "use plan B",
                vec(0.0, 1.0),
                history=[
                    DecisionCard(
                        content="use rollback plan A",
                        chat_time=NOW,
                        user_ids=[],
                        embedding=Q,
                    )
                ],
            ),
            decision("ship weekly", vec(0.8, 0.6)),
            decision("ship daily", vec(0.6, 0.8)),
        ],
    )
    b = create(
        space.id,
        "b",
        [
            decision(
                "keep the cache",
                vec(0.0, 0.0, 1.0),
                conflicts=[
                    ConflictCard(
                        content="drop the cache before rollback",
                        chat_time=NOW,
                        user_ids=[],
                        embedding=vec(0.9, 0.0, 0.1),
                    )
                ],
            ),
            Timeline(
                content="rollback drill done", chat_time=NOW, user_ids=[], embedding=vec(0.5, 0.5)
            ),
        ],
    )
    retired = create(
        space.id,
        "retired",
        [Experience(content="", chat_time=NOW, user_ids=[], extra={"card": CARD}, embedding=Q)],
    )
    ops = create(space.id, "ops", [decision("rollback ops", Q)], domain="ops")
    old = create(space.id, "old", [decision("rollback old", Q)], updated=NOW - timedelta(days=30))
    create(other.id, "foreign", [decision("rollback foreign", Q)])
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.project_entries SET status = 1 WHERE topic_id = %s", (retired,)
        )
    yield {"space": space, "a": a, "b": b, "ops": ops, "old": old, "retired": retired,
           "topics": [a, b, retired, ops, old]}  # fmt: skip
    pg_db.delete_space(space.id)
    pg_db.delete_space(other.id)


RECENT = [TopicFilter(update_time=TimeRange(gte=NOW - timedelta(days=1)))]


def test_embedding_hits_fold_children_into_their_decision(pg_db, world):
    hits = pg_db.search_entries_by_embedding(
        None,
        [world["space"].id],
        Q,
        topic_ids=world["topics"],
        domains=["dev"],
        filters=RECENT,
        per_topic=2,
    )
    got = [(h.entry.topic_id, h.entry.content, round(h.score, 3)) for h in hits]
    assert got == [
        (world["a"], "use plan B", 1.0),  # its history row matched exactly
        (world["b"], "keep the cache", 0.994),  # its conflict row matched
        (world["a"], "ship weekly", 0.8),
        (world["b"], "rollback drill done", 0.707),
    ]
    first = hits[0].entry
    assert first.status == EntryStatus.ACTIVE and first.space_id == world["space"].id
    assert [h.content for h in first.history] == ["use rollback plan A"]
    assert [c.content for c in hits[1].entry.conflicts] == ["drop the cache before rollback"]


def test_embedding_scope_filters(pg_db, world):
    space_id, topics = world["space"].id, world["topics"]
    found = {
        h.entry.topic_id
        for h in pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=topics)
    }
    assert found == {world["a"], world["b"], world["ops"], world["old"]}  # retired skipped
    ops = pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=topics, domains=["ops"])
    assert [h.entry.content for h in ops] == ["rollback ops"]
    assert pg_db.search_entries_by_embedding(None, [], Q, topic_ids=topics) == []
    assert pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=[]) == []
    assert (
        pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=topics, per_topic=0) == []
    )


def test_fulltext_matches_any_term_and_folds_children(pg_db, world):
    space_id, topics = world["space"].id, world["topics"]
    hits = pg_db.search_entries_by_fulltext(
        None, [space_id], "rollback nothing", topic_ids=topics, domains=["dev"], filters=RECENT
    )
    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True) and all(s > 0 for s in scores)
    by_topic: dict[str, list] = {}
    for hit in hits:
        by_topic.setdefault(hit.entry.topic_id, []).append(hit.entry.content)
    assert by_topic[world["a"]] == ["use plan B"]  # history row
    assert set(by_topic[world["b"]]) == {"keep the cache", "rollback drill done"}  # conflict
    assert set(by_topic) == {world["a"], world["b"]}
    assert pg_db.search_entries_by_fulltext(None, [space_id], "   ", topic_ids=topics) == []
    assert pg_db.search_entries_by_fulltext(None, [space_id], "nothing", topic_ids=topics) == []


@pytest.fixture
def tied(pg_db):
    """Three topics whose entries tie on score, with child rows, a retired experience and a
    source conversation each."""
    from memos.project_dbs.item import Source

    space, _ = pg_db.create_space("search-tied", "s", domains=[Domain(domain="dev")])

    def decision(content, embedding, **kw):
        return Decision(content=content, chat_time=NOW, user_ids=[], embedding=embedding, **kw)

    topics = []
    for i in range(3):
        entries = [
            decision(
                f"plan {i}",
                vec(0.0, 1.0),
                history=[
                    DecisionCard(
                        content="rollback rollback", chat_time=NOW, user_ids=[], embedding=Q
                    )
                ],  # fmt: skip
                conflicts=[
                    ConflictCard(
                        content="rollback drill",
                        chat_time=NOW,
                        user_ids=[],
                        embedding=vec(0.6, 0.8),
                    )
                ],  # fmt: skip
            ),
            decision("rollback", Q),
            decision("rollback", Q),
            Timeline(content="rollback drill", chat_time=NOW, user_ids=[], embedding=vec(0.6, 0.8)),
            Experience(content="", chat_time=NOW, user_ids=[], extra={"card": CARD}, embedding=Q),
        ]
        (result,) = pg_db.apply_changes(
            None,
            TopicChangeSet(
                space_id=space.id,
                accept_time=NOW,
                creates=[
                    TopicCreate(domain="dev", topic_name=f"t{i}", topic_summary="s",
                                topic_description="d", first_chat_time=NOW, last_chat_time=NOW,
                                sources=[Source(conversation_id=f"c{i}")] if i < 2 else [],
                                entries=entries)
                ],
            )
        )  # fmt: skip
        topics.append(result.topic_id)
    with pg_db._tx() as cur:  # retire the experience of the first topic
        cur.execute(
            """UPDATE project_memory.project_entries SET status = 1
               WHERE topic_id = %s AND entry_type = 'experience'""",
            (topics[0],),
        )
    # t2 has no source conversation: its conversation_ids is empty (ties without a session)
    yield {"space": space, "topics": topics}
    pg_db.delete_space(space.id)


def _store_rows(pg_db, topic_ids, per_topic, query="", vector=None, session=None):
    """The entry query of RetrievalStore._topics (second stage), as the store runs it."""
    import json

    from tests.project_dbs.legacy_store_sql import TOPICS, _ranked, legacy_cursor

    cols = """COALESCE(x.parent_decision_id,x.id) AS id,t.space_id,t.id AS topic_id,
              t.conversation_ids,x.entry_type AS kind"""
    params = {
        "tenant": None,
        "spaces": None,
        "domains": [],
        "k": per_topic,
        "query": query,
        "session": session,
        "config": "project_memory.zh",
        "vector": None if vector is None else json.dumps(vector),
        "ids": topic_ids,
    }
    with legacy_cursor(pg_db.pool) as cur:
        rows = _ranked(
            cur,
            cols,
            TOPICS + " JOIN project_entries x ON x.topic_id=t.id",
            "t.id=ANY(%(ids)s) AND (x.status=0 OR x.parent_decision_id IS NOT NULL)",
            params,
            "x",
            semantic=vector is not None,
            per_topic=True,
        )
    return [(r["topic_id"], r["id"], r["measure"]) for r in rows]


@pytest.mark.parametrize("per_topic", [1, 2, 10])
def test_topic_ids_reproduce_the_retrieval_store_entry_query(pg_db, tied, per_topic):
    space_id = tied["space"].id
    ids = [tied["topics"][2], tied["topics"][0], "topic_missing"]
    expected = _store_rows(pg_db, ids, per_topic, query="rollback drill")
    hits = pg_db.search_entries_by_fulltext(
        None, [space_id], "rollback drill", topic_ids=ids, per_topic=per_topic
    )
    assert expected and [(h.entry.topic_id, h.entry.id, h.score) for h in hits] == expected
    expected = [(t, i, 1 - m) for t, i, m in _store_rows(pg_db, ids, per_topic, vector=Q)]
    hits = pg_db.search_entries_by_embedding(
        None, [space_id], Q, topic_ids=ids, per_topic=per_topic
    )
    assert expected and [(h.entry.topic_id, h.entry.id, h.score) for h in hits] == expected
    # child rows fold into their decision; the retired experience stays out
    first = [h.entry.entry_type for h in hits if h.entry.topic_id == tied["topics"][0]]
    assert "experience" not in first
    assert all(h.entry.status == EntryStatus.ACTIVE for h in hits)


def test_topic_ids_stay_inside_the_scope_and_the_given_topics(pg_db, tied, world):
    space_id = tied["space"].id
    hits = pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=[tied["topics"][1]])
    assert {h.entry.topic_id for h in hits} == {tied["topics"][1]}
    # topics of another space are not recalled through topic_ids
    assert pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=[world["a"]]) == []
    assert pg_db.search_entries_by_fulltext(None, [space_id], "rollback", topic_ids=[]) == []
    assert pg_db.search_entries_by_fulltext(None, [space_id], "rollback", topic_ids=["x"]) == []


def test_entry_search_gives_the_same_rows_inside_a_transaction(pg_db, tied):
    space_id, ids = tied["space"].id, tied["topics"]
    with pg_db.transaction(1000) as cur:
        for session in ("c1", None):
            assert pg_db.search_entries_by_fulltext(
                cur, [space_id], "rollback", topic_ids=ids, conversation_id=session
            ) == pg_db.search_entries_by_fulltext(
                None, [space_id], "rollback", topic_ids=ids, conversation_id=session
            )
            assert pg_db.search_entries_by_embedding(
                cur, [space_id], Q, topic_ids=ids, conversation_id=session
            ) == pg_db.search_entries_by_embedding(
                None, [space_id], Q, topic_ids=ids, conversation_id=session
            )


def test_topic_ids_order_ties_by_the_current_conversation(pg_db, tied):
    """Like the store, ties put the entries of topics from the current conversation first."""
    ids = tied["topics"]
    for session in ("c1", "c2", None):
        expected = _store_rows(pg_db, ids, 10, query="rollback", session=session)
        hits = pg_db.search_entries_by_fulltext(
            None,
            [tied["space"].id],
            "rollback",
            topic_ids=ids,
            per_topic=10,
            conversation_id=session,
        )
        assert [(h.entry.topic_id, h.entry.id, h.score) for h in hits] == expected
        expected = [
            (t, i, 1 - m) for t, i, m in _store_rows(pg_db, ids, 10, vector=Q, session=session)
        ]
        hits = pg_db.search_entries_by_embedding(
            None, [tied["space"].id], Q, topic_ids=ids, per_topic=10, conversation_id=session
        )
        assert [(h.entry.topic_id, h.entry.id, h.score) for h in hits] == expected


# ---------- topics: the first stage of RetrievalStore._topics ----------
@pytest.fixture
def tied_topics(pg_db):
    """Topics of two spaces and two domains whose text and vectors tie, each from its own
    source conversation, plus one that matches neither the text nor (no vector) the query."""
    from memos.project_dbs.item import Source

    spaces = [
        pg_db.create_space("topics-tied", f"s{n}", domains=[Domain(domain="dev"), Domain(domain="ops")])[0]
        for n in range(2)
    ]  # fmt: skip
    creates = [  # space, domain, name, embedding, conversation
        (0, "dev", "rollback drill", Q, "c0"), (0, "dev", "rollback drill", Q, "c1"),
        (0, "ops", "rollback drill", Q, "c2"), (0, "dev", "rollback plan drill", vec(0.6, 0.8), "c3"),
        (0, "dev", "deploy notes", None, "c4"), (1, "dev", "rollback drill", Q, "c1"),
    ]  # fmt: skip
    for space, domain, name, embedding, conversation in creates:
        pg_db.apply_changes(
            None,
            TopicChangeSet(
                space_id=spaces[space].id,
                accept_time=NOW,
                creates=[
                    TopicCreate(domain=domain, topic_name=name, topic_summary="s",
                                topic_description="d", first_chat_time=NOW, last_chat_time=NOW,
                                sources=[Source(conversation_id=conversation)],
                                embedding=embedding)
                ],
            )
        )  # fmt: skip
    yield [s.id for s in spaces]
    for space in spaces:
        pg_db.delete_space(space.id)


def _store_topics(pg_db, spaces, domains, session, k, query="", vector=None):
    """The topic query of RetrievalStore._topics (first stage), as the store runs it."""
    import json

    from tests.project_dbs.legacy_store_sql import DOMAIN, SPACE, TOPICS, _ranked, legacy_cursor

    params = {
        "tenant": None,
        "spaces": spaces,
        "domains": list(domains or []),
        "k": k,
        "query": query,
        "session": session,
        "config": "project_memory.zh",
        "vector": None if vector is None else json.dumps(vector),
    }
    cols = "t.id,t.space_id,t.conversation_ids,'topic' AS kind"
    with legacy_cursor(pg_db.pool) as cur:
        rows = _ranked(cur, cols, TOPICS, f"{SPACE} AND {DOMAIN}", params, "t",
                       semantic=vector is not None)  # fmt: skip
    return [(r["id"], r["space_id"], r["measure"], session in r["conversation_ids"]) for r in rows]


@pytest.mark.parametrize("session", [None, "c1", "c3", "nope"])
@pytest.mark.parametrize("k", [1, 2, 10])
def test_topic_recall_reproduces_the_retrieval_store_topic_query(pg_db, tied_topics, session, k):
    a, b = tied_topics
    for spaces in ([a], [a, b]):
        for domains in (None, ["dev"]):
            expected = _store_topics(pg_db, spaces, domains, session, k, query="rollback drill")
            hits = pg_db.search_topics_by_fulltext(
                None, spaces, "rollback drill", domains=domains, top_k=k, conversation_id=session
            )
            got = [(h.topic.id, h.topic.space_id, h.score, h.in_conversation) for h in hits]
            assert expected and got == expected, (spaces, domains)
            expected = [
                (i, s, 1 - m, c)
                for i, s, m, c in _store_topics(pg_db, spaces, domains, session, k, vector=Q)
            ]
            hits = pg_db.search_topics_by_embedding(
                None, spaces, Q, domains=domains, top_k=k, conversation_id=session
            )
            got = [(h.topic.id, h.topic.space_id, h.score, h.in_conversation) for h in hits]
            assert expected and got == expected, (spaces, domains)


# ---------- across the scope (no topic_ids), entry types, top_k ----------
def test_scope_wide_search_without_topic_ids(pg_db, world):
    space_id = world["space"].id
    hits = pg_db.search_entries_by_embedding(None, [space_id], Q)
    # every topic of the space with a match; the retired experience and the foreign space stay out
    assert {h.entry.topic_id for h in hits} == {world["a"], world["b"], world["ops"], world["old"]}
    assert all(h.entry.space_id == space_id for h in hits)
    scores = [h.score for h in hits]
    assert scores == sorted(scores, reverse=True)
    # per_topic caps each topic, top_k the whole result (best first)
    one_each = pg_db.search_entries_by_embedding(None, [space_id], Q, per_topic=1)
    assert len(one_each) == 4 and len({h.entry.topic_id for h in one_each}) == 4
    top = pg_db.search_entries_by_embedding(None, [space_id], Q, top_k=3)
    assert [h.entry.content for h in top] == [h.entry.content for h in hits[:3]]
    assert {h.entry.content for h in top} == {"use plan B", "rollback ops", "rollback old"}
    assert pg_db.search_entries_by_embedding(None, [space_id], Q, top_k=0) == []
    # filters and domains still apply without topic_ids
    recent = pg_db.search_entries_by_embedding(None, [space_id], Q, filters=RECENT)
    assert world["old"] not in {h.entry.topic_id for h in recent}
    ops = pg_db.search_entries_by_embedding(None, [space_id], Q, domains=["ops"])
    assert [h.entry.content for h in ops] == ["rollback ops"]


def test_entry_types_narrow_the_search(pg_db, world):
    space_id = world["space"].id
    timeline = pg_db.search_entries_by_embedding(None, [space_id], Q, entry_types=["timeline"])
    assert [(h.entry.entry_type, h.entry.content) for h in timeline] == [
        ("timeline", "rollback drill done")
    ]
    decisions = pg_db.search_entries_by_fulltext(
        None, [space_id], "rollback", entry_types=["decision"]
    )
    assert decisions and {h.entry.entry_type for h in decisions} == {"decision"}
    # a decision matched through its conflict row still counts as a decision
    assert "keep the cache" in {h.entry.content for h in decisions}
    both = pg_db.search_entries_by_fulltext(
        None, [space_id], "rollback", entry_types=["decision", "timeline"]
    )
    assert {h.entry.entry_type for h in both} == {"decision", "timeline"}
    assert pg_db.search_entries_by_fulltext(None, [space_id], "rollback", entry_types=[]) == []
    assert (
        pg_db.search_entries_by_embedding(None, [space_id], Q, entry_types=["experience"]) == []
    )  # the only experience is retired


def test_options_are_keyword_only(pg_db, world):
    """topic_ids used to be the fourth positional argument; passing it there now raises
    instead of being taken for the domains."""
    with pytest.raises(TypeError):
        pg_db.search_entries_by_fulltext(None, [world["space"].id], "rollback", [world["a"]])
