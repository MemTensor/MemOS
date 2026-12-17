"""PostgreSQL-only checks of search_entries_by_embedding / _fulltext."""

from datetime import datetime, timedelta, timezone

import pytest

from memos.project_dbs.item import (
    ConflictCard,
    Decision,
    DecisionCard,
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
CARD = {"task": "rollback", "problem": "p", "apply_steps": "q"}


def vec(*head: float) -> list[float]:
    return [*head, *([0.0] * (DIM - len(head)))]


Q = vec(1.0)  # the query vector


@pytest.fixture
def world(pg_db):
    """Three topics in one space plus a foreign space with a perfect match."""
    space = pg_db.create_space("search-entries", "s")
    other = pg_db.create_space("search-entries", "o")

    def create(space_id, name, entries, updated=NOW):
        (result,) = pg_db.apply_changes(
            None,
            TopicChangeSet(
                space_id=space_id,
                accept_time=NOW,
                creates=[
                    TopicCreate(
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
        if updated != NOW:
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
    ops = create(space.id, "ops", [decision("rollback ops", Q)])
    old = create(space.id, "old", [decision("rollback old", Q)], updated=NOW - timedelta(days=30))
    create(other.id, "foreign", [decision("rollback foreign", Q)])
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.project_entries SET status = 1 WHERE %s = ANY(topic_ids)",
            (retired,),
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
        topic_ids=[world["a"], world["b"], world["retired"], world["old"]],
        filters=RECENT,
        per_topic=2,
    )
    assert all(h.topic_id in h.entry.topic_ids for h in hits)
    got = [(h.topic_id, h.entry.content, round(h.score, 3)) for h in hits]
    assert set(got[:2]) == {
        (world["a"], "use plan B", 1.0),  # its history row matched exactly
        (world["old"], "rollback old", 1.0),  # the entry is recent even though its topic is old
    }
    assert got[2:] == [
        (world["b"], "keep the cache", 0.994),  # its conflict row matched
        (world["a"], "ship weekly", 0.8),
        (world["b"], "rollback drill done", 0.707),
    ]
    plan = next(hit.entry for hit in hits if hit.entry.content == "use plan B")
    assert plan.status == EntryStatus.ACTIVE and plan.space_id == world["space"].id
    assert [h.content for h in plan.history] == ["use rollback plan A"]
    assert [c.content for c in hits[2].entry.conflicts] == ["drop the cache before rollback"]


def test_embedding_scope_filters(pg_db, world):
    space_id, topics = world["space"].id, world["topics"]
    found = {
        h.topic_id for h in pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=topics)
    }
    assert found == {world["a"], world["b"], world["ops"], world["old"]}  # retired skipped
    ops = pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=[world["ops"]])
    assert [h.entry.content for h in ops] == ["rollback ops"]
    assert pg_db.search_entries_by_embedding(None, [], Q, topic_ids=topics) == []
    assert pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=[]) == []
    assert (
        pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=topics, per_topic=0) == []
    )


@pytest.fixture
def tied(pg_db):
    """Three topics whose entries tie on score, with child rows, a retired experience and a
    source conversation each."""
    from memos.project_dbs.item import Source

    space = pg_db.create_space("search-tied", "s")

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
                    TopicCreate(topic_name=f"t{i}", topic_summary="s",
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
               WHERE %s = ANY(topic_ids) AND entry_type = 'experience'""",
            (topics[0],),
        )
    # t2 has no source conversation: its conversation_ids is empty (ties without a session)
    yield {"space": space, "topics": topics}
    pg_db.delete_space(space.id)


def test_topic_ids_stay_inside_the_scope_and_the_given_topics(pg_db, tied, world):
    space_id = tied["space"].id
    hits = pg_db.search_entries_by_embedding(None, [space_id], Q, topic_ids=[tied["topics"][1]])
    assert all(h.topic_id in h.entry.topic_ids for h in hits)
    assert {h.topic_id for h in hits} == {tied["topics"][1]}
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
