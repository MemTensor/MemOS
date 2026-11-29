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
            )
        )
        if updated != NOW:  # filters compare the topic modification time
            with pg_db._tx() as cur:
                cur.execute(
                    "UPDATE project_memory.topics SET update_time = %s WHERE id = %s",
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
    yield {"space": space, "a": a, "b": b, "ops": ops, "old": old}
    pg_db.delete_space(space.id)
    pg_db.delete_space(other.id)


RECENT = [TopicFilter(update_time=TimeRange(gte=NOW - timedelta(days=1)))]


def test_embedding_hits_fold_children_and_group_by_topic(pg_db, world):
    hits = pg_db.search_entries_by_embedding(
        [world["space"].id], Q, domains=["dev"], filters=RECENT, per_topic=2
    )
    got = [(h.entry.topic_id, h.entry.content, round(h.score, 3)) for h in hits]
    assert got == [
        (world["a"], "use plan B", 1.0),  # its history row matched exactly
        (world["a"], "ship weekly", 0.8),
        (world["b"], "keep the cache", 0.994),  # its conflict row matched
        (world["b"], "rollback drill done", 0.707),
    ]
    first = hits[0].entry
    assert first.status == EntryStatus.ACTIVE and first.space_id == world["space"].id
    assert [h.content for h in first.history] == ["use rollback plan A"]
    assert [c.content for c in hits[2].entry.conflicts] == ["drop the cache before rollback"]
    top1 = pg_db.search_entries_by_embedding([world["space"].id], Q, domains=["dev"],
                                             filters=RECENT, top_k=1)  # fmt: skip
    assert {h.entry.topic_id for h in top1} == {world["a"]} and len(top1) == 3


def test_embedding_scope_filters(pg_db, world):
    space_id = world["space"].id
    topics = {h.entry.topic_id for h in pg_db.search_entries_by_embedding([space_id], Q)}
    assert topics == {world["a"], world["b"], world["ops"], world["old"]}  # retired skipped
    ops = pg_db.search_entries_by_embedding([space_id], Q, domains=["ops"])
    assert [h.entry.content for h in ops] == ["rollback ops"]
    assert pg_db.search_entries_by_embedding([], Q) == []
    assert pg_db.search_entries_by_embedding([space_id], Q, top_k=0) == []
    assert pg_db.search_entries_by_embedding([space_id], Q, per_topic=0) == []


def test_fulltext_matches_any_term_and_folds_children(pg_db, world):
    space_id = world["space"].id
    hits = pg_db.search_entries_by_fulltext(
        [space_id], "rollback nothing", domains=["dev"], filters=RECENT
    )
    by_topic: dict[str, list] = {}
    for hit in hits:
        by_topic.setdefault(hit.entry.topic_id, []).append(hit)
    assert list(by_topic) == sorted(by_topic, key=lambda t: -max(h.score for h in by_topic[t]))
    assert [h.entry.content for h in by_topic[world["a"]]] == ["use plan B"]  # history row
    assert {h.entry.content for h in by_topic[world["b"]]} == {  # conflict row and timeline
        "keep the cache",
        "rollback drill done",
    }
    for topic_hits in by_topic.values():
        scores = [h.score for h in topic_hits]
        assert scores == sorted(scores, reverse=True)
    assert all(h.score > 0 for h in hits)
    assert pg_db.search_entries_by_fulltext([space_id], "   ") == []
    assert pg_db.search_entries_by_fulltext([space_id], "nothing") == []


# ---------- topic_ids: the second stage of RetrievalStore._topics ----------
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
            TopicChangeSet(
                space_id=space.id,
                accept_time=NOW,
                creates=[
                    TopicCreate(domain="dev", topic_name=f"t{i}", topic_summary="s",
                                topic_description="d", first_chat_time=NOW, last_chat_time=NOW,
                                sources=[Source(conversation_id=f"c{i}")], entries=entries)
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
    yield {"space": space, "topics": topics}
    pg_db.delete_space(space.id)


def _store_rows(pg_db, topic_ids, per_topic, query="", vector=None, session=None):
    """The entry query of RetrievalStore._topics (second stage), as the store runs it."""
    import json

    from memos.project_memory.store import TOPICS, RetrievalStore, _ranked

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
    with RetrievalStore(pg_db.pool).cursor() as cur:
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
        [space_id], "rollback drill", topic_ids=ids, per_topic=per_topic
    )
    assert expected and [(h.entry.topic_id, h.entry.id, h.score) for h in hits] == expected
    expected = [(t, i, 1 - m) for t, i, m in _store_rows(pg_db, ids, per_topic, vector=Q)]
    hits = pg_db.search_entries_by_embedding([space_id], Q, topic_ids=ids, per_topic=per_topic)
    assert expected and [(h.entry.topic_id, h.entry.id, h.score) for h in hits] == expected
    # child rows fold into their decision; the retired experience stays out
    first = [h.entry.entry_type for h in hits if h.entry.topic_id == tied["topics"][0]]
    assert "experience" not in first
    assert all(h.entry.status == EntryStatus.ACTIVE for h in hits)


def test_topic_ids_stay_inside_the_scope_and_the_given_topics(pg_db, tied, world):
    space_id = tied["space"].id
    hits = pg_db.search_entries_by_embedding([space_id], Q, topic_ids=[tied["topics"][1]])
    assert {h.entry.topic_id for h in hits} == {tied["topics"][1]}
    # topics of another space are not recalled through topic_ids
    assert pg_db.search_entries_by_embedding([space_id], Q, topic_ids=[world["a"]]) == []
    assert pg_db.search_entries_by_fulltext([space_id], "rollback", topic_ids=[]) == []
    assert pg_db.search_entries_by_fulltext([space_id], "rollback", topic_ids=["x"]) == []
    # top_k does not cap the given topics
    many = pg_db.search_entries_by_embedding([space_id], Q, top_k=1, topic_ids=tied["topics"])
    assert {h.entry.topic_id for h in many} == set(tied["topics"])


def test_topic_ids_order_ties_by_the_current_conversation(pg_db, tied):
    """Like the store, ties put the entries of topics from the current conversation first."""
    ids = tied["topics"]
    for session in ("c1", "c2", None):
        expected = _store_rows(pg_db, ids, 10, query="rollback", session=session)
        hits = pg_db.search_entries_by_fulltext(
            [tied["space"].id], "rollback", topic_ids=ids, per_topic=10, conversation_id=session
        )
        assert [(h.entry.topic_id, h.entry.id, h.score) for h in hits] == expected
        expected = [
            (t, i, 1 - m) for t, i, m in _store_rows(pg_db, ids, 10, vector=Q, session=session)
        ]
        hits = pg_db.search_entries_by_embedding(
            [tied["space"].id], Q, topic_ids=ids, per_topic=10, conversation_id=session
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

    from memos.project_memory.store import DOMAIN, SPACE, TOPICS, RetrievalStore, _ranked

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
    with RetrievalStore(pg_db.pool).cursor() as cur:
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
                spaces, "rollback drill", domains=domains, top_k=k, conversation_id=session
            )
            got = [(h.topic.id, h.topic.space_id, h.score, h.in_conversation) for h in hits]
            assert expected and got == expected, (spaces, domains)
            expected = [
                (i, s, 1 - m, c)
                for i, s, m, c in _store_topics(pg_db, spaces, domains, session, k, vector=Q)
            ]
            hits = pg_db.search_topics_by_embedding(
                spaces, Q, domains=domains, top_k=k, conversation_id=session
            )
            got = [(h.topic.id, h.topic.space_id, h.score, h.in_conversation) for h in hits]
            assert expected and got == expected, (spaces, domains)
