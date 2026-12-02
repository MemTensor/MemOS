from __future__ import annotations

import pytest

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_legacy_migrate import apply_migration, plan_migration
from memos.project_memory.add_view import RelationalProjectView
from memos.project_memory.types import (
    PROJECT_EPISODE,
    PROJECT_EXPERIENCE,
    PROJECT_MESSAGE,
    PROJECT_SPACE,
    PROJECT_TASK,
    PROJECT_TOPIC,
    ExperienceCard,
)
from tests.project_memory import test_add_store


add_store = test_add_store.add_store
CHAT_TIME = "2026-11-19T10:00:00+08:00"


def _node(kind, identifier, space, memory="", **properties):
    return {
        "id": identifier,
        "memory": memory,
        "metadata": {
            "memory_type": kind,
            "user_name": space,
            "status": "activated",
            "created_at": CHAT_TIME,
            "updated_at": CHAT_TIME,
            **properties,
        },
    }


def _legacy_snapshot():
    space = "legacy-space"
    card = ExperienceCard(
        id="experience",
        space_id=space,
        principle="Run tests",
        time=CHAT_TIME,
        topic_ids=["topic-a", "topic-b"],
    )
    orphan = ExperienceCard(id="orphan", space_id=space, principle="Keep a backup", time=CHAT_TIME)
    return [
        _node(PROJECT_SPACE, space, space, space_name="Legacy", domains=[{"name": "development"}]),
        _node(PROJECT_TOPIC, "topic-a", space, domain="development", topic_name="Build"),
        _node(PROJECT_TOPIC, "topic-b", space, domain="development", topic_name="Test"),
        _node(PROJECT_EXPERIENCE, "experience", space, **card.to_props()),
        _node(PROJECT_EXPERIENCE, "orphan", space, **orphan.to_props()),
        _node(
            PROJECT_MESSAGE,
            "node-message",
            space,
            "Run the tests",
            conversation_id="chat",
            message_id="message",
            role="member",
            role_id="owner",
            chat_time=CHAT_TIME,
        ),
        _node(
            PROJECT_TASK,
            "task",
            "__project_memory_index__",
            task_id="task",
            user_id="owner",
            create_time=CHAT_TIME,
            space_ids=[space],
            message_ids=["node-message"],
            memory_ids=["topic-b"],
            status="completed",
        ),
        _node(
            PROJECT_EPISODE,
            "episode",
            space,
            conversation_id="chat",
            message_ids=["node-message"],
            episode_state="closed",
            topic_id="topic-b",
            domains=["development"],
            create_time=CHAT_TIME,
        ),
    ]


def test_migration_preserves_identity_and_archives_exceptions(add_store, project_db):
    plan = plan_migration(_legacy_snapshot(), {"legacy-space": "project-a"}, "project-a")
    assert plan.report()["counts"]["messages"] == 1
    apply_migration(add_store, plan)
    assert [d.domain for d in project_db.list_domains("legacy-space")] == ["development"]
    # The experience lives in its last topic and keeps the other legacy topic links.
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute(
            "SELECT topic_id, extra->'legacy_topic_ids' AS legacy FROM project_entries "
            "WHERE id = 'experience'"
        )
        row = cursor.fetchone()
    assert [*row["legacy"], row["topic_id"]] == ["topic-a", "topic-b"]
    assert plan.archive.get_experience("orphan", "legacy-space").principle == "Keep a backup"
    episode = add_store.load_episode("episode")
    assert episode["outcome"] == "committed"
    assert episode["messages"][0]["origin_task_id"] == "task"
    # A legacy Episode becomes a message_seq range, its Topic and its add_jobs receipt.
    assert (episode["message_seq_start"], episode["message_seq_end"]) == (1, 1)
    assert episode["topic_id"] == "topic-b" and episode["stage"] == 5  # DONE
    assert episode["task_ranges"] == {"task": [1, 1]}
    assert AddAcceptance(add_store, db=project_db).status("task", "owner")["memory_views"][
        "project"
    ]["memory_ids"] == ["topic-b"]
    with pytest.raises(ValueError, match="already exists"):
        apply_migration(add_store, plan)
    assert project_db.list_topics("legacy-space").total == 2


def test_migration_requires_a_trusted_scope_mapping():
    with pytest.raises(ValueError, match="mapping"):
        plan_migration(_legacy_snapshot(), {}, "project-a")


def test_partial_legacy_episode_is_readable_without_being_resubmitted(add_store, project_db):
    source = _legacy_snapshot()
    next(node for node in source if node["id"] == "episode")["metadata"]["episode_state"] = (
        "pending"
    )
    task = next(node for node in source if node["id"] == "task")
    task["metadata"]["status"] = "in_progress"
    plan = plan_migration(source, {"legacy-space": "project-a"}, "project-a")
    assert any(exception["id"] == "episode" for exception in plan.report()["archive_only"])
    assert plan.episodes == []
    apply_migration(add_store, plan)
    view = RelationalProjectView(add_store, legacy=plan.archive)
    assert [m.id for m in plan.archive.list_messages("legacy-space", "chat")] == ["message"]
    assert view.legacy_task_status("task", "other") is None
    assert view.legacy_task_status("task", "owner")["status"] == "failed"
    project_db.clear_space("legacy-space")
    assert view.legacy_task_status("task", "owner") is None


def test_legacy_postgres_source_remains_unchanged(add_store):
    """The legacy source is the old graph store's `memory` table; reading it changes nothing."""
    import json
    import os

    from uuid import uuid4

    import psycopg2

    from psycopg2 import sql

    from memos.project_memory.add_legacy import read_legacy_postgres

    dsn = os.environ["PG_TEST_DSN"]
    schema = f"legacy_source_{uuid4().hex}"
    with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        cur.execute(
            sql.SQL(
                "CREATE TABLE {}.memory (seq BIGSERIAL, id TEXT PRIMARY KEY, properties JSONB NOT NULL)"
            ).format(sql.Identifier(schema))
        )
        for node in _legacy_snapshot():
            cur.execute(
                sql.SQL("INSERT INTO {}.memory (id, properties) VALUES (%s, %s::jsonb)").format(
                    sql.Identifier(schema)
                ),
                (node["id"], json.dumps({**node["metadata"], "memory": node["memory"]})),
            )
    try:
        snapshot = read_legacy_postgres(dsn, schema)
        plan = plan_migration(snapshot, {"legacy-space": "project-a"}, "project-a")
        apply_migration(add_store, plan)
        assert read_legacy_postgres(dsn, schema) == snapshot
        assert add_store.load_episode("episode")["outcome"] == "committed"
        assert len(add_store.read_topics("legacy-space")) == 2
    finally:
        with psycopg2.connect(dsn) as conn, conn.cursor() as cur:
            cur.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))


def test_migration_rolls_back_space_on_failed_topic_insert(add_store):
    from psycopg2.errors import ForeignKeyViolation

    plan = plan_migration(_legacy_snapshot(), {"legacy-space": "project-a"}, "project-a")
    plan.topics[-1]["domain_id"] = "not-in-source"
    with pytest.raises(ForeignKeyViolation):
        apply_migration(add_store, plan)
    assert add_store.read_space("legacy-space") is None
    assert add_store.read_topics("legacy-space") == []
