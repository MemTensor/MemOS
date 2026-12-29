"""PostgreSQL-only checks of search_entries_by_embedding / _fulltext."""

import json

from datetime import datetime, timedelta, timezone

import pytest

from memos.project_dbs import sql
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


def test_timeline_dedup_uses_all_peers_before_search_filters(pg_db, world):
    space_id, a, b = world["space"].id, world["a"], world["b"]
    source = {"episode_id": "first", "source_refs": [{"msg": 1}]}
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT id FROM project_memory.project_entries
                WHERE space_id = %s AND entry_type = 'timeline'""",
            (space_id,),
        )
        (original,) = cur.fetchone()

        def insert(key, topics, content, extra, kind="timeline", *, searchable=True):
            cur.execute(
                """INSERT INTO project_memory.project_entries
                    (id, space_id, topic_ids, entry_type, content, extra, chat_time, embedding)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s::vector)""",
                (
                    key,
                    space_id,
                    topics,
                    kind,
                    content,
                    json.dumps(extra),
                    NOW,
                    str(Q) if searchable else None,
                ),
            )

        # A duplicate in another membership hides the whole row, even when the
        # peer does not match the text, vector, entry type or requested Topic.
        insert("mirror", [b], "up date one。", {}, "decision", searchable=False)
        insert("hidden", [a, b], "update one", source)
        insert("earlier", [b], "up date two!", source, searchable=False)
        insert("later", [a, b], "update two", source)
        insert("other-source", [a, b], "update two", {**source, "source_refs": [{"msg": 2}]})
        insert("derived", [a], "update two", {"derived_from": "mirror"})
        insert("first", [a], "update three", source)
        insert("second", [a], "update three!", source)
        insert("legacy-a", [a], "update four", {})
        insert("legacy-b", [a], "update four", {})

        # With no Topic, a Decision only masks reports in its own Episode.
        insert("unfiled-decision", [], "update five", source, "decision")
        insert("same-episode", [], "update five", source)
        insert("new-episode", [], "update five", {"episode_id": "next"})
        insert("no-episode", [], "update five", {})
        insert("unfiled-a", [], "update six", source)
        insert("unfiled-b", [], "update six", source)
        for query in ("update", Q):
            for topics in ([a], None):
                statement, params = sql.search_entries(
                    pg_db.schema, [space_id], query, None, None, 20, topics, ["timeline"], None
                )
                cur.execute(statement, params)
                expected = {
                    (a, "other-source"),
                    (b, "other-source"),
                    (a, "first"),
                    (a, "legacy-a"),
                    (a, "legacy-b"),
                }
                if topics is None:
                    expected.update(
                        (f"unfiled:{space_id}", key)
                        for key in ("new-episode", "no-episode", "unfiled-a")
                    )
                    if query == Q:
                        expected.add((b, original))
                hits = {(topic, key) for topic, key, _ in cur.fetchall()}
                assert hits == expected


def test_timeline_search_avoids_pairwise_comparisons(pg_db, world):
    def nodes(plan):
        yield plan
        for child in plan.get("Plans", []):
            yield from nodes(child)

    with pg_db._tx() as cur:
        cur.execute(
            """INSERT INTO project_memory.project_entries
                (id, space_id, topic_ids, entry_type, content, chat_time, embedding, extra)
                SELECT 'progress-' || n, %s, ARRAY[CASE WHEN n=1 THEN %s ELSE %s END],
                       'timeline', 'step ' || n, now(),
                       %s::vector, jsonb_build_object('episode_id', 'ep-' || (n / 2))
                FROM generate_series(1, 1000) n""",
            (world["space"].id, world["b"], world["a"], str(Q)),
        )
        cur.execute("ANALYZE project_memory.project_entries")
        for query in (Q, "step", "1"):
            statement, params = sql.search_entries(
                pg_db.schema, [world["space"].id], query, None, 120, 120, None, None, None
            )
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON, TIMING OFF) " + statement, params)
            plan = cur.fetchone()[0][0]["Plan"]
            assert plan["Actual Rows"] == (1 if query == "1" else 120)
            # Count work instead of timing the host. A per-hit rescan rejects ~1M pairs.
            pairs = sum(
                n.get("Rows Removed by Join Filter", 0) * n["Actual Loops"] for n in nodes(plan)
            )
            assert pairs < 10_000
            if query == "step":
                # The same matched reports feed ranking and peer selection.
                # Don't run a second full-text search to find their Topics.
                assert statement.count("search_tsv @@") == 1
            if query == "1":
                # The only hit is in B. Avoid ranking the other 999 reports in A.
                assert all(
                    n["Actual Rows"] < 10 for n in nodes(plan) if n["Node Type"] == "WindowAgg"
                )


def test_options_are_keyword_only(pg_db, world):
    """topic_ids used to be the fourth positional argument; passing it there now raises
    instead of being taken for the domains."""
    with pytest.raises(TypeError):
        pg_db.search_entries_by_fulltext(None, [world["space"].id], "rollback", [world["a"]])


def test_entry_session_tie_break_avoids_a_topic_subquery_per_hit(pg_db, world):
    with pg_db._tx() as cur:
        cur.execute(
            """INSERT INTO project_memory.project_entries
            (id, space_id, topic_ids, entry_type, content, chat_time, embedding)
            SELECT 'rank-'||n, %s, ARRAY[%s::text], 'experience', 'step', now(), %s::vector
            FROM generate_series(1, 300) n""",
            (world["space"].id, world["a"], str(Q)),
        )
        stmt, args = sql.search_entries(
            pg_db.schema, [world["space"].id], Q, None, 200, 200, None, ["experience"], "s"
        )
        cur.execute("EXPLAIN (ANALYZE, FORMAT JSON, TIMING OFF) " + stmt, args)
        stack = [cur.fetchone()[0][0]["Plan"]]
        while stack:
            node = stack.pop()
            if node.get("Relation Name") == "topics" and "Subplan Name" in node:
                assert node["Actual Loops"] < 200
            stack.extend(node.get("Plans", []))


def test_embedding_score_floor_filters_only_after_ranking_before_detail_reads(pg_db, world):
    from unittest.mock import patch

    from memos.project_dbs import postgres

    args = (None, [world["space"].id], Q)
    hits = pg_db.search_entries_by_embedding(*args, top_k=20)
    expected = [hit for hit in hits if hit.score >= 0.9]
    assert 0 < len(expected) < len(hits)
    with patch.object(postgres, "load_entries_by_id", wraps=postgres.load_entries_by_id) as load:
        assert pg_db.search_entries_by_embedding(*args, top_k=20, min_score=0.9) == expected
        assert load.call_args.args[1] == [hit.entry.id for hit in expected]
