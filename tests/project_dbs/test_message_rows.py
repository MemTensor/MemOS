"""PostgreSQL-only: the messages rows — insert, pending vectors, visibility-scoped search,
turn search and deletion with the messages they hold."""

import json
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
    yield ids
    # Unrestricted reads in other modules share this schema and also use m1.
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.messages WHERE project_id = %s", (ids["p"],))
        cur.execute(
            "DELETE FROM project_memory.spaces WHERE id = ANY(%s)",
            ([ids["a"], ids["b"], ids["other"]],),
        )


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


def test_message_limits_use_raw_rank_without_coverage_bonus(pg_db, world):
    search = pg_db.search_message_rows_by_fulltext
    with pg_db.transaction() as cur:
        cur.execute(
            """UPDATE project_memory.messages SET content = CASE message_seq
               WHEN 1 THEN 'cache cache cache cache' WHEN 2 THEN 'timeout'
               WHEN 3 THEN 'cache timeout retry' ELSE 'retry' END
               WHERE project_id = %s""",
            (world["p"],),
        )
        query = "Cache timeout retry cache"
        # A distinct keyword hit must not add to the raw rank.
        for spaces in ([world["a"]], [world["a"], world["b"]]):
            hits = search(cur, spaces, query, top_k=1)
            assert [h.row.message_seq for h in hits] == [1]
            assert hits[0].score == pytest.approx(0.4)
        hits = search(cur, [world["a"], world["b"]], query)
        assert [h.row.message_seq for h in hits] == [1, 3, 2, 4]
        assert hits[1].score == pytest.approx(0.3)
        assert search(cur, [world["other"]], query) == []


def test_message_identifiers_are_alternatives_and_operators_are_literal(pg_db, world):
    with pg_db.transaction() as cur:
        cur.execute(
            """UPDATE project_memory.messages SET content = CASE message_seq
               WHEN 1 THEN 'HTTP_409' WHEN 2 THEN 'HTTP status'
               WHEN 3 THEN 'retry' ELSE '409 status' END
               WHERE project_id = %s""",
            (world["p"],),
        )
        search = pg_db.search_message_rows_by_fulltext
        spaces = [world["a"], world["b"]]
        assert [h.row.message_seq for h in search(cur, spaces, "HTTP_409")] == [1]
        hits = search(cur, spaces, "HTTP_409 retry")
        assert {h.row.message_seq for h in hits} == {1, 3}
        assert search(cur, spaces, "missing | !absent") == []
        long_query = " ".join([*(f"word{i}" for i in range(23)), "HTTP_409"])
        assert [h.row.message_seq for h in search(cur, spaces, long_query)] == [1]


def test_long_unfiltered_message_input_keeps_sql_bounded():
    from memos.project_dbs import sql

    query = " ".join(f"term{i}" for i in range(500))
    statement, params = sql.message_hits("project_memory", ["s"], query, 20, None)
    assert params == [["s"], "project_memory.zh", query, 20]
    assert statement.count("plainto_tsquery") == 1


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


@pytest.mark.parametrize("prefer_hash", [False, True])
def test_evidence_reads_only_scan_visible_ranges(pg_db, world, prefer_hash) -> None:
    """A small space must not pay for the rest of a long conversation on any read."""
    from memos.project_dbs import sql

    def scanned(plan: dict) -> float:
        rows = 0
        if plan.get("Relation Name") == table:
            per_loop = plan["Actual Rows"] + plan.get("Rows Removed by Filter", 0)
            rows = per_loop * plan["Actual Loops"]
        return rows + sum(scanned(child) for child in plan.get("Plans", []))

    def rejected(plan: dict) -> float:
        pairs = plan.get("Rows Removed by Join Filter", 0) * plan["Actual Loops"]
        return pairs + sum(rejected(child) for child in plan.get("Plans", []))

    with pg_db.transaction() as cur:
        table = "messages"
        cur.execute("SAVEPOINT long_conversation")
        cur.execute(
            f"""INSERT INTO project_memory.{table}
                (id, project_id, conversation_key, message_id, message_seq, turn_seq, chunk_seq,
                 role, chunk_kind, source_path, source_start, source_end, content, token_count,
                 chat_time, accept_time, task_id)
                SELECT 'hidden-' || n, %s, %s, 'm' || n, n, n, n,
                       'user', 'dialog', '/content', 0, 8, 'rollback', 1, now(), now(), 't'
                FROM generate_series(5, 6000) n""",
            (world["p"], world["c"]),
        )
        cur.execute(
            f"""UPDATE project_memory.{table}
                SET embedding = array_fill(1.0::real, ARRAY[%s])::vector,
                    turn_embedding = array_fill(1.0::real, ARRAY[%s])::vector
                WHERE message_seq <= 4 OR mod(message_seq, 50) = 0""",
            (DIM, DIM),
        )
        cur.execute(f"ANALYZE project_memory.{table}")
        counts = {}
        # A covers two ranges in this conversation, B covers just one.
        for name, query, expected in (
            ("text", "rollback", {"a": 3, "b": 1}),
            ("message", vec(1.0), {"a": 3, "b": 2}),
            ("turn", vec(1.0), {"a": 2, "b": 1}),
        ):
            # A hash join can win with different table statistics. Exercise
            # that planner preference for both vector searches.
            if prefer_hash and name == "message":
                cur.execute("SET LOCAL enable_nestloop = off")
                cur.execute("SET LOCAL jit = off")
            for space, rows in expected.items():
                statement, params = sql.message_hits(
                    pg_db.schema, [world[space]], query, 10, None, turns=name == "turn"
                )
                cur.execute("EXPLAIN (ANALYZE, FORMAT JSON, TIMING OFF) " + statement, params)
                plan = cur.fetchone()[0][0]["Plan"]
                assert plan["Actual Rows"] == rows
                counts[name, space] = scanned(plan)
        # Allow for rechecking pages and fetching the final hits, independent of CPU speed.
        assert max(counts.values()) < 100, counts

        # Once the same conversation spans many Episodes, don't compare
        # each message against every range in the conversation.
        cur.execute(
            """INSERT INTO project_memory.episodes
                   (id, space_id, conversation_key, message_seq_start, message_seq_end,
                    first_chat_time, last_chat_time)
               SELECT 'range-' || n, %s, %s, n * 6 - 5, n * 6, now(), now()
               FROM generate_series(2, 1000) n""",
            (world["a"], world["c"]),
        )
        cur.execute("ANALYZE project_memory.episodes")
        for turns in (False, True):
            statement, params = sql.message_hits(
                pg_db.schema, [world["a"]], vec(1.0), 10, None, turns=turns
            )
            cur.execute("EXPLAIN (ANALYZE, FORMAT JSON, TIMING OFF) " + statement, params)
            plan = cur.fetchone()[0][0]["Plan"]
            assert plan["Actual Rows"] == 10
            assert rejected(plan) < 10_000
        cur.execute("ROLLBACK TO SAVEPOINT long_conversation")


def test_evidence_deduplicates_overlapping_spaces_before_limit(pg_db, world) -> None:
    from memos.project_dbs.item import TimeRange, TopicFilter

    # Only rows 3 and 4 are in the time window. Row 3 occurs in both spaces,
    # and belongs to the same turn as row 4. Reverse input order to check ties.
    spaces = [world["b"], world["a"]]
    filters = [TopicFilter(create_time=TimeRange(eq=NOW))]
    with pg_db.transaction() as cur:
        cur.execute(
            """UPDATE project_memory.messages
                SET create_time = %s, embedding = array_fill(1.0::real, ARRAY[%s])::vector,
                    turn_embedding = array_fill(1.0::real, ARRAY[%s])::vector
                WHERE conversation_key = %s AND message_seq >= 3""",
            (NOW, DIM, DIM, world["c"]),
        )
        for search, query, expected in (
            (pg_db.search_message_rows_by_fulltext, "result rollback", [3, 4]),
            (pg_db.search_message_rows_by_embedding, vec(1.0), [3, 4]),
            (pg_db.search_turns_by_embedding, vec(1.0), [3]),
        ):
            hits = search(cur, spaces, query, top_k=2, filters=filters)
            assert [hit.row.message_seq for hit in hits] == expected
            assert (hits[0].space_id, hits[0].episode_id) == (world["a"], f"{world['h']}_e2")


@pytest.mark.parametrize("turns", [False, True])
def test_message_vector_parameter_keeps_precision_and_rejects_nonfinite_values(turns) -> None:
    from memos.project_dbs import sql

    query = vec(0.123456789012345, -1e-15)
    _, params = sql.message_hits("project_memory", ["space"], query, 10, None, turns=turns)
    encoded = params[-2]
    assert json.loads(encoded) == query
    assert not any(map(str.isspace, encoded))
    for invalid in (float("nan"), float("inf"), -float("inf")):
        with pytest.raises(ValueError):
            sql.message_hits("project_memory", ["space"], vec(invalid), 10, None, turns=turns)


def test_common_terms_bound_message_dedup_without_losing_sources(pg_db, world) -> None:
    from memos.project_dbs import sql

    spaces = [world["b"], world["a"]]
    with pg_db.transaction() as cur:
        # The best hit is visible twice. A row matching just the common term
        # must still fill the next slot, with the original score and Episode.
        cur.execute(
            """UPDATE project_memory.messages
               SET content = CASE WHEN message_seq = 3 THEN 'common rare' ELSE 'common' END
               WHERE project_id = %s""",
            (world["p"],),
        )
        query = "common rare"
        search = pg_db.search_message_rows_by_fulltext
        all_hits = search(cur, spaces, query, top_k=10)
        assert [h.row.message_seq for h in all_hits] == [3, 1, 2, 4]
        assert (all_hits[0].space_id, all_hits[0].episode_id) == (world["a"], f"{world['h']}_e2")
        assert search(cur, spaces, query, top_k=2) == all_hits[:2]

        statement, params = sql.message_hits(pg_db.schema, spaces, query, 2, None)
        cur.execute("EXPLAIN (ANALYZE, FORMAT JSON, TIMING OFF) " + statement, params)
        stack = [cur.fetchone()[0][0]["Plan"]]
        dedup_rows = []
        while stack:
            node = stack.pop()
            if node["Node Type"] == "Unique":
                dedup_rows.append(node["Plans"][0]["Actual Rows"])
            stack.extend(node.get("Plans", []))
        assert dedup_rows == [2 * len(spaces)]


def test_fulltext_keeps_cross_project_ties_in_original_order(pg_db, world) -> None:
    # Different projects can have identical conversation, chunk and rank.
    # Compare a finite scope with the unrestricted search over the same rows.
    spaces = [world["a"], world["other"]]
    with pg_db.transaction() as cur:
        cur.execute("SAVEPOINT tied_projects")
        cur.execute(
            """INSERT INTO project_memory.episodes
                (id, space_id, conversation_key, message_seq_start, message_seq_end,
                 first_chat_time, last_chat_time)
                VALUES (%s, %s, %s, 1, 40, now(), now())""",
            (world["h"] + "_other", world["other"], world["c"]),
        )
        cur.execute(
            """UPDATE project_memory.episodes SET message_seq_end = 40
               WHERE space_id = %s AND message_seq_start = 3""",
            (world["a"],),
        )
        cur.execute("DELETE FROM project_memory.messages WHERE project_id = %s", (world["p"],))
        for project in (world["p"], "other_" + world["h"]):
            pg_db.insert_messages(
                cur, [row(project, world["c"], i, "shared") for i in range(1, 41)]
            )
        search = pg_db.search_message_rows_by_fulltext
        for k in (3, 4, 7, 9):
            expected = search(cur, None, "shared", top_k=k)
            assert len(expected) == k
            assert search(cur, spaces, "shared", top_k=k) == expected
        cur.execute("ROLLBACK TO SAVEPOINT tied_projects")


def test_vector_search_scores_each_visible_row_once_across_spaces(pg_db, world) -> None:
    from memos.project_dbs import sql

    with pg_db.transaction() as cur:
        cur.execute(
            """UPDATE project_memory.messages SET embedding = %s::vector,
                   turn_embedding = %s::vector WHERE project_id = %s""",
            (str(vec(1.0)), str(vec(1.0)), world["p"]),
        )
        # Count calls to the distance expression without relying on plan node names
        # or wall time. Both spaces cover row 3, but its vector is stored only once.
        cur.execute("SAVEPOINT scoring")
        cur.execute("CREATE TEMP SEQUENCE scored")
        for turns in (False, True):
            cur.execute("ALTER SEQUENCE pg_temp.scored RESTART")
            statement, params = sql.message_hits(
                pg_db.schema, [world["b"], world["a"]], vec(1.0), 10, None, turns=turns
            )
            counted = statement.replace(
                "%s::vector", "(CASE WHEN nextval('pg_temp.scored') > 0 THEN %s::vector END)"
            )
            cur.execute(counted, params)
            assert len(cur.fetchall()) == (2 if turns else 4)
            cur.execute("SELECT last_value FROM pg_temp.scored")
            assert cur.fetchone()[0] == 4
        cur.execute("ROLLBACK TO SAVEPOINT scoring")


def test_vector_search_chooses_best_visible_turn_row_before_limit(pg_db, world) -> None:
    spaces = [world["b"], world["a"]]
    with pg_db.transaction() as cur:
        # Partially backfilled and inconsistent legacy Turns still use the best
        # visible vector. The first row in a Turn need not be its best match.
        cur.execute(
            """UPDATE project_memory.messages SET turn_embedding = CASE message_seq
                    WHEN 1 THEN %s::vector WHEN 2 THEN %s::vector WHEN 4 THEN %s::vector END
               WHERE project_id = %s""",
            (str(vec(0.0, 1.0)), str(vec(1.0)), str(vec(0.8, 0.6)), world["p"]),
        )
        for scope in (spaces, None):
            hits = pg_db.search_turns_by_embedding(cur, scope, vec(1.0), top_k=2)
            assert [(h.row.message_seq, h.space_id) for h in hits] == [
                (2, world["a"]),
                (4, world["b"]),
            ]
            assert [h.score for h in hits] == pytest.approx([1.0, 0.8])
        hits = pg_db.search_turns_by_embedding(cur, [world["a"]], vec(1.0), top_k=1)
        assert [h.row.message_seq for h in hits] == [2]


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
