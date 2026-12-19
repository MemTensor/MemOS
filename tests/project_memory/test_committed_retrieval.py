"""Read Add commits through the public retrieval projections."""

import os
import uuid

import pytest

from memos.project_memory.add_commit import _bind_episode_topics, commit_changeset
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import prepare_merge
from memos.project_memory.add_store import json_value
from memos.project_memory.add_view import RelationalProjectView
from memos.project_memory.config import postgres_config
from memos.project_memory.index import Vector
from memos.project_memory.store import RetrievalStore, Scope
from memos.project_memory.views import parse_time_filter
from tests.project_memory.helpers import add_store_on, insert_message, project_db_on


@pytest.fixture
def setup(monkeypatch):
    dsn = os.environ.get("PG_TEST_DSN")
    if not dsn:
        pytest.skip("PG_TEST_DSN is required for committed retrieval")
    from psycopg2 import sql

    tenant = f"tenant-{uuid.uuid4().hex}"
    store = add_store_on(
        {
            **postgres_config(3),
            "text_search_parser": "simple",
            "dsn": dsn,
            "schema_name": f"test_committed_retrieval_{uuid.uuid4().hex}",
        },
    )
    view = RelationalProjectView(store)
    project_db = project_db_on(dsn, store.schema_name)
    space = project_db.create_space(tenant, "Ledger").id
    try:
        yield (
            store,
            view,
            RetrievalStore(project_db),
            tenant,
            space,
            project_db,
        )
    finally:
        project_db.close()
        with store.transaction() as cursor:
            cursor.execute(
                sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(store.schema_name))
            )
        store.pool.closeall()


def _episode(store, space, eid, text):
    """An Episode at S4 over one member message."""
    with store.transaction() as cursor:
        cursor.execute("SELECT project_id FROM spaces WHERE id = %s", (space,))
        project_id = cursor.fetchone()["project_id"]
        insert_message(cursor, project_id, eid, eid, 1, "user", text)
        cursor.execute(
            """INSERT INTO episodes(id, space_id, conversation_key, message_seq_start,
                          message_seq_end, first_chat_time, last_chat_time)
               VALUES (%s,%s,%s,1,1,now(),now())""",
            (eid, space, eid),
        )
        cursor.execute(
            """INSERT INTO add_jobs(episode_id, space_id, conversation_key, user_id,
                          task_ids, stage, accept_time, organize_result)
               VALUES (%s,%s,%s,'user','{task}',4,now(),%s)""",
            (
                eid,
                space,
                eid,
                json_value(
                    {
                        "task_ranges": {"task": [1, 1]},
                        "task_owners": {"task": {"user_id": "user"}},
                    }
                ),
            ),
        )


def _staged_episode(store, space, eid, text, draft):
    """An Episode at S4 that Formation has not filed into a Topic yet."""
    with store.transaction() as cursor:
        cursor.execute("SELECT project_id FROM spaces WHERE id = %s", (space,))
        project_id = cursor.fetchone()["project_id"]
        insert_message(cursor, project_id, eid, eid, 1, "user", text)
        cursor.execute(
            """INSERT INTO episodes(id, space_id, conversation_key, message_seq_start,
                          message_seq_end, first_chat_time, last_chat_time)
               VALUES (%s,%s,%s,1,1,now(),now())""",
            (eid, space, eid),
        )
        cursor.execute(
            """INSERT INTO add_jobs(episode_id, space_id, conversation_key, user_id,
                          task_ids, stage, accept_time, drafts, organize_result)
               VALUES (%s,%s,%s,'user','{task}',4,now(),%s,%s)""",
            (
                eid,
                space,
                eid,
                json_value([draft]),
                json_value(
                    {
                        "task_ranges": {"task": [1, 1]},
                        "task_owners": {"task": {"user_id": "user"}},
                    }
                ),
            ),
        )


def _changeset(space, eid, text, basis):
    draft = {
        "kind": "timeline",
        "content": text,
        "draft_id": eid,
        "episode_id": eid,
        "origin_task_id": "task",
        "origin": "member",
        "authors": ["user"],
        "chat_time": "2026-11-19T11:00:00+08:00",
        "quote": text,
        "source_refs": [
            {"message_id": eid, "source_path": "/content", "start": 0, "end": len(text)}
        ],
    }
    out = prepare_merge(
        None,
        {
            "episode_id": eid,
            "space_id": space,
            "staging": None,
            "staged_updates": [],
            "formation": None,
            "warnings": [],
            "assignments": [
                {"topic": basis, "episodes": [{"id": eid, "space_id": space, "drafts": [draft]}]}
            ],
        },
    )
    out["topics"][0]["topic"]["topic_summary"] = text
    return out


def _commit(store, space, eid, text, basis):
    _episode(store, space, eid, text)

    def embed(texts):
        return [[0.1, 0.2, 0.3] for _ in texts]

    edit = index_changeset(_changeset(space, eid, text, basis), embed, 3, model_id="fixture")
    with store.transaction() as cursor:
        (topic_id,) = commit_changeset(cursor, eid, edit, key=f"{eid}:1")["topic_ids"]
    return topic_id


def _recall(retrieval, tenant, space, query, vector=None):
    hits, _ = retrieval.recall(Scope(tenant, (space,)), query, vector, None, 9, threshold=0)
    return hits


def test_committed_topic_entries_and_vectors_are_searchable(setup):
    store, _, retrieval, tenant, space, _ = setup
    basis = {
        "id": "topic-pool",
        "space_id": space,
        "version": None,
        "topic_name": "连接池配置",
        "topic_summary": "",
        "topic_description": "",
    }
    topic_id = _commit(store, space, "e1", "连接池大小改为 16", basis)
    (hit,) = _recall(retrieval, tenant, space, "连接池大小改为")
    assert hit.data["id"] == topic_id and "domain" not in hit.data
    assert "rank_time" not in hit.data  # no ranking key any more
    (timeline,) = hit.entries
    assert timeline.group == "timelines" and timeline.data["content"] == "连接池大小改为 16"
    vector = Vector(model="fixture", values=[0.1, 0.2, 0.3])
    assert _recall(retrieval, tenant, space, "完全不相关的词", vector)

    (current,) = store.read_topics(space)
    _commit(store, space, "e2", "连接池超时改为 30 秒", {**current, "domain": "开发"})
    (hit,) = _recall(retrieval, tenant, space, "连接池大小改为 连接池超时改为")
    assert len(hit.entries) == 2
    with store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT version FROM topics WHERE id = %s", (topic_id,))
        assert cursor.fetchone()["version"] == 2


def test_clear_rename_delete_follow_the_add_space(setup):
    store, view, retrieval, tenant, space, project_db = setup
    basis = {
        "id": "topic-a",
        "space_id": space,
        "version": None,
        "topic_name": "月报归档",
        "topic_summary": "",
        "topic_description": "",
    }
    topic_id = _commit(store, space, "a1", "月报归档到 archive 目录", basis)

    (hit,) = _recall(retrieval, tenant, space, "月报归档到")
    assert hit.data["id"] == topic_id

    _commit(store, space, "a2", "月报保留十二个月", {**basis, "id": "topic-b"})
    assert _recall(retrieval, tenant, space, "月报保留十二个月")
    project_db.clear_space(space)
    assert not _recall(retrieval, tenant, space, "月报保留十二个月")
    project_db.delete_space(space)
    with pytest.raises(LookupError):
        retrieval.validate(Scope(tenant, (space,)))


def test_list_hides_a_topic_until_its_entries_are_committed(setup):
    store, _, retrieval, tenant, space, _ = setup
    basis = {
        "id": "topic-plan",
        "space_id": space,
        "version": None,
        "topic_name": "缓存检查",
        "topic_summary": "",
        "topic_description": "",
    }
    topic_id = _commit(store, space, "plan", "缓存命中率检查", basis)
    listed = retrieval.list_topics(Scope(tenant, (space,)), 1, 10, {})
    assert [topic["id"] for topic in listed["topic_detail_list"]] == [topic_id]
    # S3 creates the Topic row when it attaches the plan; only S4's commit (mark_topics)
    # stamps committed_at, and List shows published memory only.
    with store.transaction() as cursor:
        cursor.execute(
            "UPDATE topics SET extra = extra - 'committed_at' WHERE id = %s", (topic_id,)
        )
    listed = retrieval.list_topics(Scope(tenant, (space,)), 1, 10, {})
    assert listed["topic_detail_list"] == [] and listed["total"] == 0


def test_list_orders_topics_by_conversation_time_and_entries_by_page_order(setup):
    from memos.project_memory.topic_projection import topic_snapshot

    store, _, retrieval, tenant, space, _ = setup
    newer = _commit(
        store,
        space,
        "n1",
        "日报归档到 daily 目录",
        {
            "id": "placeholder-newer",
            "space_id": space,
            "version": None,
            "topic_name": "日报归档",
            "topic_summary": "",
            "topic_description": "",
        },
    )
    older = _commit(
        store,
        space,
        "o1",
        "周报归档到 weekly 目录",
        {
            "id": "placeholder-older",
            "space_id": space,
            "version": None,
            "topic_name": "周报归档",
            "topic_summary": "",
            "topic_description": "",
        },
    )
    with store.transaction() as cursor:
        # The older Topic has the later conversation; the list follows conversation time.
        cursor.execute(
            """UPDATE topics SET update_time = update_time - interval '1 hour',
                      last_chat_time = now() + interval '3 days'
               WHERE id = %s""",
            (older,),
        )
    listed = retrieval.list_topics(Scope(tenant, (space,)), 1, 10, {})
    assert [topic["id"] for topic in listed["topic_detail_list"]] == [older, newer]

    topic = {
        "id": "t",
        "topic_name": "n",
        "topic_summary": "",
        "topic_description": "",
        "create_time": "2026-11-19T00:00:00+00:00",
        "update_time": "2026-11-19T00:00:00+00:00",
        "sources": [],
        "decisions": [
            {"id": "plain", "content": "a", "time": "2026-11-19T03:00:00+00:00", "user_ids": ["x"]},
            {
                "id": "conflicted",
                "content": "b",
                "time": "2026-11-19T01:00:00+00:00",
                "user_ids": ["x"],
                "conflicts": [{"content": "c", "time": "2026-11-19T02:00:00+00:00"}],
            },
            {
                "id": "shared",
                "content": "d",
                "time": "2026-11-19T00:00:00+00:00",
                "user_ids": ["x", "y"],
            },
        ],
        "experiences": [
            {"id": "low", "time": "2026-11-19T00:00:00+00:00", "confidence": 0.9, "card": {}},
            {
                "id": "verified",
                "time": "2026-11-19T00:00:00+00:00",
                "confidence": 0.5,
                "exp_status": "verified",
                "card": {},
            },
        ],
        "timeline": [
            {"id": "late", "content": "2", "time": "2026-11-19T02:00:00+00:00"},
            {"id": "early", "content": "1", "time": "2026-11-19T01:00:00+00:00"},
        ],
    }
    snapshot = topic_snapshot(topic)
    assert [d.id for d in snapshot.decisions] == ["conflicted", "shared", "plain"]
    assert [e.id for e in snapshot.experiences] == ["verified", "low"]
    assert [t.id for t in snapshot.timeline] == ["early", "late"]


def test_episode_search_and_detail_check_scope_and_own_time(setup):
    store, _, retrieval, tenant, space, project_db = setup
    _episode(store, space, "episode-original", "Record the release rollback procedure")
    with store.transaction() as cursor:
        cursor.execute(
            """UPDATE episodes SET episode_summary=%s, content=%s, create_time='2026-03-02T00:00Z',
                    last_chat_time='2026-03-06T00:00Z', embedding='[0.1,0.2,0.3]'
               WHERE id=%s""",
            ("Published release rollback procedure", "Complete rollback turn", "episode-original"),
        )
    scope = Scope(tenant, (space,))
    other = Scope(tenant, (project_db.create_space(tenant, "Other").id,))
    vector = Vector(model="fixture", values=[0.1, 0.2, 0.3])
    valid = parse_time_filter({"and": [{"updated_at": {"gte": "2026-03-05T00:00:00Z"}}]})
    excluded = parse_time_filter({"and": [{"created_at": {"gte": "2026-03-05T00:00:00Z"}}]})
    (hit,) = retrieval.search_episodes(scope, "rollback", None, 5, 0.45, [valid])
    assert hit["id"] == "episode-original"
    assert retrieval.search_episodes(scope, "unrelated", vector, 5, 0.45, [valid]) == [
        {**hit, "relativity": 1.0}
    ]
    assert retrieval.search_episodes(scope, "rollback", vector, 5, 0.45, [excluded]) == []
    assert retrieval.search_episodes(other, "rollback", vector, 5, 0.45) == []
    detail = retrieval.get(scope, hit["id"], valid)
    assert detail["kind"] == "episode"
    assert detail["episode_text"] == "Complete rollback turn"
    assert retrieval.get(scope, hit["id"], excluded) is None
    assert retrieval.get(other, hit["id"]) is None


def test_an_episode_not_filed_into_a_topic_is_still_searchable(setup):
    store, _, retrieval, tenant, space, project_db = setup
    text = "连接池大小改为 16"
    draft = {
        "kind": "decision",
        "content": text,
        "draft_id": "d1",
        "episode_id": "staged",
        "origin_task_id": "task",
        "origin": "member",
        "authors": ["user"],
        "chat_time": "2026-11-19T11:00:00+08:00",
        "quote": text,
        "source_refs": [
            {"message_id": "staged", "source_path": "/content", "start": 0, "end": len(text)}
        ],
    }
    _staged_episode(store, space, "staged", text, draft)
    from tests.project_memory.helpers import active_hub

    changes = prepare_merge(
        active_hub(),
        {
            "episode_id": "staged",
            "space_id": space,
            "staging": {"episode_id": "staged", "reason": "NO_CONFIRMED_TOPIC"},
            "staged_updates": [],
            "formation": None,
            "warnings": [],
            "assignments": [],
            "staging_episode": {
                "id": "staged",
                "space_id": space,
                "drafts": [draft],
                "speaker_ids": ["user"],
                "anchors": [],
                "first_chat_time": "2026-11-19T11:00:00+08:00",
                "last_chat_time": "2026-11-19T11:00:00+08:00",
            },
        },
        store=store,
    )
    with store.transaction() as cursor:
        receipt = commit_changeset(cursor, "staged", changes, key="staged:1")
        cursor.execute("SELECT id, topic_ids FROM project_entries WHERE entry_type = 'decision'")
        (row,) = cursor.fetchall()
    assert receipt["outcome"] == "staged" and receipt["topic_ids"] == []
    assert row["topic_ids"] == []
    assert project_db.get_entry(row["id"]).id == row["id"]
    hits, _ = retrieval.recall(Scope(tenant, (space,)), text, None, None, 9, 0)
    assert any(hit.data["id"] == row["id"] for hit in hits)
    scope = Scope(tenant, (space,))
    detail = retrieval.get(scope, row["id"])
    assert detail is not None
    assert detail["topic_ids"] == [] and detail["space_id"] == space
    assert not detail.get("topic_name")
    assert detail["kind"] == "decision" and detail["content"] == text
    assert detail["sources"][0]["quote"] == text
    assert retrieval.get(Scope(tenant, ("another-space",)), row["id"]) is None
    assert retrieval.get(scope, draft["draft_id"]) is None
    included = parse_time_filter({"updated_at": detail["update_time"]})
    excluded = parse_time_filter({"created_at": {"lt": "2000-01-01"}})
    assert retrieval.get(scope, row["id"], included) == detail
    assert retrieval.get(scope, row["id"], excluded) is None
    # Formation files the Episode: its unfiled entries follow the Topic, not copied.
    with store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO topics(id, space_id, topic_name, topic_summary,
                     topic_description, first_chat_time, last_chat_time)
               VALUES ('topic-real',%s,'连接池','连接池','连接池配置',now(),now())""",
            (space,),
        )
        _bind_episode_topics(cursor, ["staged"], "topic-real")
        cursor.execute("SELECT topic_ids FROM project_entries WHERE id = %s", (row["id"],))
        assert cursor.fetchone()["topic_ids"] == ["topic-real"]
