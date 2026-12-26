"""Project memory SQL belongs in project_dbs.sql, including dynamic query builders."""

import ast
import re

from pathlib import Path


ROOT = Path(__file__).resolve().parents[2] / "src" / "memos"
STATEMENT = re.compile(
    r"^\s*(?:SELECT\s|INSERT INTO\s|UPDATE\s|DELETE FROM\s|WITH\s"
    r"|CREATE (?:SCHEMA|TABLE|TEXT SEARCH)\s|SET (?:LOCAL|TRANSACTION)\s|SAVEPOINT\s"
    r"|(?:RELEASE|ROLLBACK TO) SAVEPOINT\s)"
)


def test_no_inline_statements():
    paths = [
        p
        for pkg in ("project_memory", "project_dbs")
        for p in (ROOT / pkg).rglob("*.py")
        if p != ROOT / "project_dbs/sql.py"
    ]
    leaks = []
    for path in paths:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Constant)
                and isinstance(node.value, str)
                and STATEMENT.match(node.value)
            ):
                leaks.append(f"{path.relative_to(ROOT)}:{node.lineno}")
    assert not leaks, leaks


def test_claim_uses_only_jobs_for_stage_ordering():
    from memos.project_dbs import sql
    from memos.project_dbs.item import AddStage

    for stage in (
        AddStage.SEGMENT,
        AddStage.EXTRACT,
        AddStage.ORGANIZE_TOPICS,
        AddStage.ORGANIZE_ENTRIES,
    ):
        for limited in (False, True):
            statement = sql.claim_job("sandbox", stage, limit_inflight=limited)
            # A plan contains an "episodes" JSON array. Claiming still cannot
            # depend on the episodes table for stage ordering.
            assert not re.search(r"\b(?:FROM|JOIN)\s+(?:sandbox\.)?episodes\b", statement, re.I)
            assert ("p.episode_id = j.previous_episode_id" in statement) == (
                stage != AddStage.EXTRACT
            )


def test_topic_page_binds_space_and_applies_publication_filter_to_count_and_rows():
    from memos.project_dbs import sql

    space = "space with 'quotes'"
    count, rows, params = sql.topic_page("sandbox", space, None, published_only=True)
    assert params == [space]
    for statement in (count, rows):
        assert "sandbox.topics" in statement
        assert "committed_at" in statement
        assert space not in statement
    assert rows.count("%s") == count.count("%s") + 2  # limit and offset


def test_preview_entries_scopes_entries_to_space_and_page_topics():
    from memos.project_dbs import sql

    statement = sql.preview_entries("sandbox")
    assert "e.space_id = %s" in statement
    assert "owned.topic_id = ANY(%s)" in statement


def test_topic_search_binds_conversation_between_measure_and_scope():
    from memos.project_dbs import sql

    text, args = sql.search_topics("sandbox", ["space"], "query", None, 5, "session")
    assert args == ["session", "sandbox.zh", "query", ["space"], 5]
    vector, args = sql.search_topics("sandbox", ["space"], [], None, 5, "session")
    assert args == ["[]", "session", ["space"], 5]
    assert "ORDER BY measure DESC" in text
    assert "ORDER BY measure ASC" in vector


def test_message_visibility_distinguishes_unrestricted_and_empty_scopes():
    from memos.project_dbs import sql

    all_spaces, params = sql.covering_episode("tenant", None)
    assert params == [] and "ANY(%s)" not in all_spaces
    restricted, params = sql.covering_episode("tenant", [])
    assert params == [[]] and "e.space_id = ANY(%s)" in restricted
    for statement in (all_spaces, restricted):
        assert "s.project_id = m.project_id" in statement
        assert "m.message_seq BETWEEN e.message_seq_start AND e.message_seq_end" in statement


def test_schema_substitution_only_replaces_complete_identifiers():
    from memos.project_dbs import sql

    template = "SELECT project_memory_id FROM project_memory.spaces"
    assert sql.for_schema(template, "sandbox") == "SELECT project_memory_id FROM sandbox.spaces"
    assert sql.for_schema(template, sql.SCHEMA) == template


def test_migration_runs_once_in_the_configured_schema(pg_conn, scratch_schema):
    from memos.project_dbs.postgres import migrate_schema

    schema = scratch_schema("pm_sql_migration_test")
    migrations = (("test", "CREATE TABLE project_memory.test_marker (id int)"),)
    with pg_conn.cursor() as cur:
        cur.execute(f"CREATE SCHEMA {schema}")
        assert migrate_schema(cur, migrations, schema) == ["test"]
        assert migrate_schema(cur, migrations, schema) == []
        cur.execute("SELECT to_regclass(%s) IS NOT NULL", (f"{schema}.test_marker",))
        assert cur.fetchone() == (True,)


def test_search_uses_same_validated_vector_encoding_for_all_groups():
    import json

    import pytest

    from memos.project_dbs import sql

    def bindings(vector):
        return [
            sql.search_topics("sandbox", ["s"], vector, None, 5, "session")[1][0],
            sql.search_entries("sandbox", ["s"], vector, None, 10, 2, None, None, None)[1][0],
            sql.search_episodes("sandbox", ["s"], vector, 5, None)[1][0],
            sql.message_hits("sandbox", ["s"], vector, 5, None)[1][-2],
        ]

    values = [i / 7 for i in range(10)]
    encoded = bindings(values)
    assert len(set(encoded)) == 1
    assert json.loads(encoded[0]) == values
    with pytest.raises(ValueError):
        bindings([float("nan")])


def test_topic_search_ranks_keys_before_fetching_full_rows():
    from memos.project_dbs import sql

    for query in ("release", [0.2, 0.4]):
        statement, _ = sql.search_topics("sandbox", ["space"], query, None, 4, "session")
        ranking, details = statement.split("LIMIT %s")
        assert "t.topic_description" not in ranking
        assert "t.topic_description" in details
        assert "in_conversation DESC NULLS LAST" in details
