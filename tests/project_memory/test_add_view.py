from __future__ import annotations

from types import SimpleNamespace

from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_view import RelationalProjectView
from tests.project_memory import test_add_store
from tests.project_memory.helpers import task_status


add_store = test_add_store.add_store


def seed_space(store, space_id: str, project_id: str, name: str) -> None:
    """A Space with its project owner as a plain row."""
    with store.transaction() as cursor:
        cursor.execute(
            "INSERT INTO spaces (id, project_id, space_name) VALUES (%s, %s, %s)",
            (space_id, project_id, name),
        )


def test_reads_topic_and_entry(add_store, project_db):
    seed_space(add_store, "space", "project-a", "A")
    with add_store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO topics (id, space_id, topic_name, topic_summary, topic_description,
                                   first_chat_time, last_chat_time)
               VALUES ('topic', 'space', 'Release', 'Choose Python', 'Runtime', now(), now())""",
        )
        cursor.execute(
            """INSERT INTO project_entries (id, topic_ids, space_id, entry_type, content,
                                           chat_time, user_ids)
               VALUES ('decision', ARRAY['topic'], 'space', 'decision', 'Choose Python', now(),
                       '{member}')"""
        )
    (topic,) = project_db.get_topics_detail(None, ["topic"], with_entries=False)
    assert topic.space_id == "space"
    assert project_db.get_entry("decision").content == "Choose Python"


def test_delete_topics_by_id_across_spaces(add_store, project_db):
    """Topics are deleted by ID wherever they are; entries cascade, unknown IDs are ignored."""
    view = RelationalProjectView(add_store)
    for space_id in ("s1", "s2"):
        seed_space(add_store, space_id, "p", space_id)
    with add_store.transaction() as cursor:
        for topic_id, space_id in (("topic_a", "s1"), ("topic_keep", "s1"), ("topic_b", "s2")):
            cursor.execute(
                """INSERT INTO topics (id, space_id, topic_name, topic_summary,
                                       topic_description, first_chat_time, last_chat_time)
                   VALUES (%s, %s, 'T', '', '', now(), now())""",
                (topic_id, space_id),
            )
            cursor.execute(
                """INSERT INTO project_entries (id, topic_ids, space_id, entry_type, content,
                                               chat_time, user_ids)
                   VALUES (%s, ARRAY[%s], %s, 'decision', 'D', now(), '{member}')""",
                (f"decision_of_{topic_id}", topic_id, space_id),
            )

    assert view.delete_topics_by_id(["topic_b", "topic_a", "topic_a", "topic_gone"]) == [
        "topic_a",
        "topic_b",
    ]
    assert view.delete_topics_by_id([]) == []
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT id FROM topics ORDER BY id")
        assert [row["id"] for row in cursor.fetchall()] == ["topic_keep"]
        cursor.execute("SELECT unnest(topic_ids) AS topic_id FROM project_entries ORDER BY 1")
        assert [row["topic_id"] for row in cursor.fetchall()] == ["topic_keep"]
    # Spaces and domains stay
    assert project_db.get_space("s2") is not None


def test_service_delete_without_space_uses_relational_delete(add_store, project_db):
    """service.delete with Topic IDs only goes to the relational delete (the production path)."""
    from memos.project_memory.service import ProjectMemoryService

    view = RelationalProjectView(add_store)
    seed_space(add_store, "s1", "p", "s1")
    with add_store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO topics (id, space_id, topic_name, topic_summary,
                                   topic_description, first_chat_time, last_chat_time)
               VALUES ('topic_a', 's1', 'T', '', '', now(), now())"""
        )
    service = ProjectMemoryService(view, project_db)

    out = service.delete(SimpleNamespace(space_id=None, memory_ids=["topic_a", "topic_gone"]))

    assert out is None  # delete/memory returns no data
    assert project_db.get_topics_detail(None, ["topic_a"]) == []


def test_clear_deletes_open_episodes_and_their_jobs(add_store, project_db):
    seed_space(add_store, "space", "project-a", "A")
    accept = AddAcceptance(add_store, db=project_db)
    accept.accept(
        SimpleNamespace(
            project_id="project-a",
            user_id="member",
            space_ids=["space"],
            session_id="chat",
            task_id="task",
            messages=[{"role": "user", "content": "Project notes"}],
        )
    )
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT id FROM episodes")
        episode_id = cursor.fetchone()["id"]
    with add_store.transaction() as cursor:
        cursor.execute(
            "UPDATE spaces SET formation_version = 4, last_formation_time = now() WHERE id = 'space'"
        )
    project_db.clear_space("space")
    assert add_store.load_episode(episode_id) is None
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT count(*) AS n FROM add_jobs")
        assert cursor.fetchone()["n"] == 0
        cursor.execute("SELECT count(*) AS n FROM messages")
        assert cursor.fetchone()["n"] == 1  # messages belong to the project and stay
    assert task_status(add_store, project_db, "task") is None  # cleared with its jobs
    space = add_store.read_space("space")
    assert space["formation_version"] == 5 and space["last_formation_time"] is None
    assert space["cleared_at"] is not None
    # A new message after the clear opens an Episode without a predecessor from before it.
    accept.accept(
        SimpleNamespace(
            project_id="project-a",
            user_id="member",
            space_ids=["space"],
            session_id="chat",
            task_id="later",
            messages=[{"role": "user", "content": "More notes"}],
        )
    )
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT previous_episode_id FROM episodes")
        assert [row["previous_episode_id"] for row in cursor.fetchall()] == [None]


def test_clear_topics_removes_only_that_spaces_unfiled_entries(add_store, project_db):
    for sid in ("clear", "keep"):
        seed_space(add_store, sid, "project-a", sid)
        with add_store.transaction() as cursor:
            cursor.execute(
                """INSERT INTO project_entries (id, space_id, entry_type, content, chat_time)
                   VALUES (%s, %s, 'decision', 'Pool', now())""",
                (sid, sid),
            )
    view = RelationalProjectView(add_store)
    assert view.clear_space_topics("clear") == []
    assert project_db.get_entry("clear") is None
    assert project_db.get_entry("keep").topic_ids == []


def test_clear_deletes_staged_episodes(add_store, project_db):
    seed_space(add_store, "space", "project-a", "A")
    accept = AddAcceptance(add_store)
    (closed,) = accept.accept(
        SimpleNamespace(
            project_id="project-a",
            user_id="member",
            space_ids=["space"],
            task_id="task",
            messages=[{"role": "user", "content": "Notes"}],
        )
    ).closed_episode_ids
    with add_store.transaction() as cursor:
        cursor.execute(
            """UPDATE add_jobs SET stage = 5, drafts = '[{"kind": "decision"}]'::JSONB,
                      organize_result = organize_result || '{"staged": {"status": "active"}}'
               WHERE episode_id = %s""",
            (closed,),
        )
    (staged,) = add_store.read_staged("space")
    assert staged["staged_status"] == "active"
    project_db.clear_space("space")
    assert add_store.read_staged("space") == []
    assert add_store.load_episode(closed) is None


def test_spaces_keep_the_project_they_were_created_in(add_store, project_db):
    """create_space writes the request's project; later edits keep it, and each Space reads back."""
    from memos.project_memory.service import ProjectMemoryService

    service = ProjectMemoryService(RelationalProjectView(add_store), project_db)
    a = service.create_space("project-a", "A")
    b = service.create_space("project-b", "B")
    service.update_space(a.space_id, space_name="A2")
    with add_store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT id, project_id, space_name FROM spaces ORDER BY space_name")
        rows = [(r["id"], r["project_id"], r["space_name"]) for r in cursor.fetchall()]
    assert rows == [(a.space_id, "project-a", "A2"), (b.space_id, "project-b", "B")]
    assert service.get_space(b.space_id).project_id == "project-b"
