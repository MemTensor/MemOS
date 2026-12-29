"""HTTP retrieval against isolated schemas on PostgreSQL with pgvector and btree_gist."""

import json
import os
import time

from contextlib import ExitStack, closing, contextmanager
from datetime import datetime
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from memos.api.product_models import GetMemoryResponse, ProjectSearchResponse, SearchResponse
from memos.project_memory.index import Vector
from memos.project_memory.retrieval import ProjectRetrieval
from memos.project_memory.store import ChannelRead, RetrievalStore, Scope
from memos.project_memory.views import budget
from tests.project_memory.helpers import install_project_schema, project_db_on


VECTOR = Vector(model="fixture", values=[1, 0, 0])


@contextmanager
def sql(store):
    """Raw SQL on the test schema: fixture rows and direct edits."""
    with store.db.transaction() as cur:
        cur.execute(f"SET LOCAL search_path TO {store.db.schema}, public")
        yield cur


@pytest.fixture
def service():
    dsn = os.getenv("PG_TEST_DSN") or os.getenv("MEMOS_TEST_PROJECT_DSN")
    if not dsn:
        pytest.skip("Set PG_TEST_DSN to a PostgreSQL database with vector and btree_gist")
    schema = "read_" + uuid4().hex
    with ExitStack() as cleanup:
        # Schema installation commits independently. Even opening the first pool can fail.
        cleanup.callback(_drop_schema, dsn, schema)
        install_project_schema({"dsn": dsn, "schema_name": schema, "embedding_dimension": 3})
        project_db = project_db_on(dsn, schema)
        cleanup.callback(project_db.close)
        store = RetrievalStore(project_db)
        _seed(store)
        retrieval = ProjectRetrieval(store, lambda _: VECTOR)
        cleanup.callback(retrieval.close)
        yield retrieval


def _drop_schema(dsn, schema):
    import psycopg2

    from psycopg2 import sql as pg_sql

    with closing(psycopg2.connect(dsn)) as conn, conn, conn.cursor() as cur:
        cur.execute(
            pg_sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(pg_sql.Identifier(schema))
        )


def _seed(store):
    with sql(store) as cur:
        # Topic inserts below omit the conversation times; give them the default the
        # upstream fixture had when it added these columns.
        cur.execute("""
          ALTER TABLE topics ALTER COLUMN first_chat_time SET DEFAULT now(),
              ALTER COLUMN last_chat_time SET DEFAULT now();
          INSERT INTO spaces(id,project_id,space_name)
          VALUES ('A','tenant','A'),('B','tenant','B'),('C','other','C'),('empty','tenant','Empty');
          INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,
                             sources,conversation_ids,create_time,update_time,
                             first_chat_time,last_chat_time)
          VALUES ('topic_db','A','release','build summary','release notes',
            '[{"user_ids":["author"],"conversation_id":"builder","internal":true}]','{builder}',now(),now(),
            now(),now());
          UPDATE topics SET first_chat_time='2020-01-01T01:00:00Z', last_chat_time='2020-01-02T01:00:00Z',
                            extra='{"rank_time":"2030-01-01T00:00:00Z","committed_at":"2020-01-01T00:00:00Z"}';
          UPDATE topics SET embedding='[0,1,0]';
          INSERT INTO project_entries(id,topic_ids,space_id,entry_type,content,chat_time,extra)
          VALUES ('decision-1',ARRAY['topic_db'],'A','decision','release now',now(),'{}'),
                 ('exp-1',ARRAY['topic_db'],'A','experience','test｜build｜cache',now(),
                   '{"card":{"task":"test","problem":"build","apply_steps":"cache","why":"reuse results"},"exp_status":"verified","confidence":0.8}'),
                 ('event-1',ARRAY['topic_db'],'A','timeline','release complete',now(),'{}');
          INSERT INTO project_entries(id,topic_ids,space_id,entry_type,status,parent_decision_id,content,chat_time)
          VALUES ('old',ARRAY['topic_db'],'A','decision',1,'decision-1','release later',now());
          UPDATE project_entries SET version=4 WHERE id='exp-1';
          INSERT INTO messages(id,project_id,conversation_key,message_id,message_seq,turn_seq,
                               chunk_seq,role,tool_name,tool_call_id,chunk_kind,prefix,source_path,
                               source_start,source_end,content,token_count,chat_time,accept_time,
                               task_id)
          VALUES ('row-u','tenant','builder','u',1,1,1,'user',NULL,NULL,'dialog','','/content',
                   0,12,'release plan',2,now(),now(),'job'),
                 ('row-t','tenant','builder','t',2,1,2,'tool','build','call','tool','','/content',
                   0,21,'verbose output ERR409',4,now(),now(),'job'),
                 ('row-a','tenant','builder','a',3,1,3,'assistant',NULL,NULL,'dialog','','/content',
                   0,4,'done',1,now(),now(),'job'),
                 ('row-x','tenant','builder','x',4,2,4,'user',NULL,NULL,'dialog','','/content',
                   0,14,'hidden release',2,now(),now(),'job'),
                 ('row-u2','tenant','second','u',1,1,1,'user',NULL,NULL,'dialog','','/content',
                   0,23,'release release release',3,now(),now(),'job'),
                 ('row-u3','other','builder','u',1,1,1,'user',NULL,NULL,'dialog','','/content',
                   0,15,'foreign release',2,now(),now(),'job');
          INSERT INTO episodes(id,space_id,conversation_key,message_seq_start,message_seq_end,
                               topic_ids,episode_summary,embedding,first_chat_time,last_chat_time)
          VALUES ('ep','A','builder',1,3,ARRAY['topic_db'],'release summary','[1,0,0]',now(),now()),
                 ('ep2','A','second',1,1,ARRAY['topic_db'],'lexical only',NULL,now(),now()),
                 ('other-ep','C','builder',1,1,'{}','foreign summary','[1,0,0]',now(),now()),
                 ('partial','B','builder',2,4,'{}',NULL,NULL,now(),now());
        """)


@pytest.fixture
def client(service):
    with patch(
        "memos.api.handlers.init_server",
        return_value={
            k: Mock()
            for k in (
                "mem_scheduler",
                "llm",
                "naive_mem_cube",
                "redis_client",
                "graph_db",
                "chat_llms",
                "searcher",
                "deepsearch_agent",
                "mem_reader",
                "feedback_server",
                "reranker",
            )
        },
    ):
        from memos.api.routers import server_router
    app = FastAPI()
    from fastapi import HTTPException
    from fastapi.exceptions import RequestValidationError

    from memos.api.exceptions import APIExceptionHandler

    app.add_exception_handler(HTTPException, APIExceptionHandler.http_error_handler)
    app.add_exception_handler(RequestValidationError, APIExceptionHandler.validation_error_handler)
    app.state.project_retrieval = service

    app.include_router(server_router.router)
    with (
        patch(
            "memos.api.handlers.memory_handler.handle_get_memory",
            return_value=GetMemoryResponse(message="Personal lookup", data={}),
        ),
        TestClient(app) as http,
    ):
        yield http


def search(client, query="release", views=("project",), **options):
    return client.post(
        "/product/search",
        json={
            "query": query,
            "user_id": "another-author",
            "space_ids": "A",
            "session_id": "builder",
            "include_memory_view": views,
            **options,
        },
    )


def get(client, id_):
    return client.get("/product/get_memory/" + id_)


def test_source_operations_are_internal(client):
    paths = client.get("/openapi.json").json()["paths"]
    for endpoint in ("read_message", "grep_messages"):
        path = f"/product/{endpoint}"
        assert path not in paths
        assert client.post(path).status_code == 404


def test_space_date_filter_accepts_the_docker_timezone(client, service, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_NAIVE_TZ", "+08:00")
    with sql(service.store) as cur:
        cur.execute("UPDATE topics SET update_time='2020-01-01T17:00:00Z'")
    response = client.post(
        "/product/get_memory",
        json={
            "space_id": "A",
            "filter": {"and": [{"updated_at": {"gte": "2020-01-02", "lt": "2020-01-03"}}]},
        },
    )
    assert response.status_code == 200
    assert response.json()["data"]["total"] == 1


@pytest.mark.parametrize(
    "params",
    [
        {"view": "metadata"},
        {"view": "content"},
        {"space_id": "A"},
        {"kind": "window"},
        {"conversation_id": "builder"},
    ],
)
def test_get_memory_by_id_rejects_undocumented_query_parameters(client, params):
    response = client.get("/product/get_memory/topic_db", params=params)
    assert response.status_code == 400
    assert response.json() == {
        "code": 400,
        "message": "Memory detail accepts only its path ID and an optional project filter",
        "data": None,
        "reason": "INVALID_PARAM",
    }


def test_project_search_contract(client, service):
    with sql(service.store) as cur:
        cur.execute("""UPDATE project_entries SET content='xyzzy', create_time='2021-05-01Z' WHERE id='old';
            UPDATE project_entries SET extra='{"sources":[{"conversation_id":"builder","message_id":"a","quote":"done"}]}',
                                       create_time='2021-05-02Z' WHERE id='decision-1';
            UPDATE topics SET create_time='2021-05-03Z', update_time='2021-05-04Z' WHERE id='topic_db';""")
    response = search(client, "xyzzy", relativity=0)
    assert response.status_code == 200
    projected = ProjectSearchResponse.model_validate(response.json()).model_dump(exclude_unset=True)
    # The generic response model keeps labels in content but drops Decision-specific metadata.
    expected = response.json()
    for row in expected["data"]["project_mem"]["decisions"]:
        for field in ("status", "chat_time"):
            row.pop(field, None)
        for prior in row.get("history", []):
            for field in ("id", "status", "chat_time"):
                prior.pop(field, None)
    assert projected == expected
    data = response.json()["data"]
    assert set(data) == {"project_mem"}
    project = data["project_mem"]
    assert set(project) == {
        "topics",
        "decisions",
        "experiences",
        "timelines",
        "episodes",
        "messages",
    }
    (topic,) = project["topics"]
    assert topic["id"] == "topic_db"
    assert set(topic) == {
        "id",
        "space_id",
        "topic_name",
        "update_time",
        "content",
        "topic_description",
        "user_ids",
        "sources",
        "relativity",
        "create_time",
    }
    assert datetime.fromisoformat(topic["update_time"]) == datetime.fromisoformat(
        "2021-05-04T00:00:00Z"
    )
    assert topic["user_ids"] == ["author"]
    assert datetime.fromisoformat(topic["create_time"]) == datetime.fromisoformat(
        "2021-05-03T00:00:00+00:00"
    )
    assert topic["sources"] == [{"conversation_id": "builder", "user_ids": ["author"]}]
    (decision,) = project["decisions"]
    (archived,) = decision["history"]
    assert (decision["id"], decision["topic_ids"]) == ("decision-1", ["topic_db"])
    assert decision["content"].endswith(" | active] release now")
    assert archived["id"] == "old" and archived["content"].endswith(" | archived] xyzzy")
    assert "relativity" not in archived
    assert decision["sources"] == [
        {"conversation_id": "builder", "message_id": "a", "user_ids": []}
    ]
    assert set(decision) == {
        "id",
        "topic_ids",
        "space_id",
        "content",
        "create_time",
        "user_ids",
        "sources",
        "relativity",
        "status",
        "chat_time",
        "history",
    }
    assert (decision["status"], archived["status"]) == (0, 1)
    assert archived["reason"] is None
    assert datetime.fromisoformat(decision["create_time"]) == datetime.fromisoformat(
        "2021-05-02T00:00:00+00:00"
    )
    assert datetime.fromisoformat(archived["create_time"]) == datetime.fromisoformat(
        "2021-05-01T00:00:00+00:00"
    )
    (episode,) = project["episodes"]
    assert (episode["id"], episode["topic_ids"], episode["content"]) == (
        "ep",
        ["topic_db"],
        "release summary",
    )
    episode_detail = get(client, episode["id"]).json()["data"]
    assert episode_detail["item_type"] == "episode"
    assert episode_detail["topic_ids"] == episode["topic_ids"]
    assert project["messages"] == []
    (experience,) = search(client, "cache", relativity=0).json()["data"]["project_mem"][
        "experiences"
    ]
    assert set(experience) == {
        "id",
        "topic_ids",
        "space_id",
        "content",
        "create_time",
        "user_ids",
        "sources",
        "relativity",
        "task_intent",
        "exp_status",
        "confidence",
        "lifecycle",
    }
    assert search(client, memory_limit_number=0).status_code == 422
    assert search(client, memory_limit_number=31).status_code == 422
    properties = client.get("/openapi.json").json()["components"]["schemas"]["APISearchRequest"][
        "properties"
    ]
    removed = {"conversation_id", "domains", "project_result_format", "project_item_types"}
    assert "session_id" in properties and not (removed & properties.keys())
    for field in removed:
        rejected = search(client, **{field: "obsolete"})
        assert rejected.status_code == rejected.json()["code"] == 422
        assert field in rejected.json()["message"]


def test_search_topic_sources_preserve_known_message_ids(client, service):
    with sql(service.store) as cur:
        cur.execute("""UPDATE topics SET sources='[
            {"conversation_id":"builder","message_id":"m1","user_ids":["first","second"]},
            {"conversation_id":"builder","message_id":"m2"},
            {"conversation_id":null}]' WHERE id='topic_db'""")
    (topic,) = search(client).json()["data"]["project_mem"]["topics"]
    assert topic["sources"] == [
        {"conversation_id": "builder", "message_id": "m1", "user_ids": ["first", "second"]},
        {"conversation_id": "builder", "message_id": "m2", "user_ids": []},
        {"conversation_id": None, "user_ids": []},
    ]


def test_large_topic_lookup_uses_one_connection_and_returns_all_sources(client, service):
    from memos.api.handlers import project_retrieval as handler

    with sql(service.store) as cur:
        cur.execute("""
            INSERT INTO project_entries (id, topic_ids, space_id, entry_type, content, chat_time, extra)
            SELECT kind || '_more_' || n, ARRAY['topic_db'], 'A', kind,
                   kind || n, now(), seed.extra
            FROM (VALUES ('decision',70),('experience',6),('timeline',154)) AS counts(kind, total)
            CROSS JOIN LATERAL generate_series(1, total) n
            JOIN project_entries seed ON seed.entry_type = kind AND seed.status=0 AND seed.topic_ids=ARRAY['topic_db'];
            UPDATE project_entries SET extra = jsonb_build_object('subject', 'subject ' || id)
                WHERE entry_type='decision' AND status=0 AND id <> 'decision-1';
            UPDATE project_entries SET extra = extra || '{"sources":[{"conversation_id":"builder","message_id":"u"}]}'::jsonb
                WHERE id='decision-1';
            INSERT INTO add_jobs (episode_id, space_id, conversation_key, user_id,
                                  task_ids, stage, accept_time)
                VALUES ('ep','A','builder','member','{job}',5,now());
        """)
    pool = service.store.db.pool
    with (
        patch.object(pool, "getconn", wraps=pool.getconn) as checkout,
        patch.object(handler.logger, "info") as info,
    ):
        data = get(client, "topic_db").json()["data"]
    assert [len(data[key]) for key in ("decisions", "experiences", "timeline")] == [71, 7, 155]
    assert {d["id"]: (d["content"], d["subject"]) for d in data["decisions"]} == {
        "decision-1": ("release now", None),
        **{
            f"decision_more_{n}": (f"decision{n}", f"subject decision_more_{n}")
            for n in range(1, 71)
        },
    }
    decision = next(item for item in data["decisions"] if item["id"] == "decision-1")
    assert decision["sources"][0]["user_ids"] == ["member"]
    assert decision["history"]
    checkout.assert_called_once()
    log = " ".join(str(call) for call in info.call_args_list)
    for stage in ("queue_ms", "checkout_ms", "main_ms", "submitters_ms", "assemble_ms"):
        assert stage in log
    assert "release now" not in log


@pytest.mark.parametrize("memory_id", ["decision-1", "ep"])
def test_single_entry_and_episode_lookup_reuse_transaction(client, service, memory_id):
    pool = service.store.db.pool
    with patch.object(pool, "getconn", wraps=pool.getconn) as checkout:
        assert get(client, memory_id).json()["data"]["id"] == memory_id
    checkout.assert_called_once()


def test_lookup_releases_connection_while_table_is_still_locked(client, service, monkeypatch):
    from threading import Event

    from memos.api.handlers import project_retrieval as handler

    monkeypatch.setenv("PROJECT_MEMORY_GET_TIMEOUT_MS", "150")
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    pool = service.store.db.pool
    returned = Event()
    putconn = pool.putconn

    def release(conn):
        putconn(conn)
        returned.set()

    with sql(service.store) as cur:
        cur.execute("LOCK TABLE project_entries IN ACCESS EXCLUSIVE MODE")
        with (
            patch.object(pool, "putconn", release),
            patch.object(handler.logger, "warning") as warn,
        ):
            assert get(client, "topic_db").status_code == 500
            assert returned.wait(1), "database still blocked after the HTTP timeout"
        assert "main" in str(warn.call_args_list)
    monkeypatch.setenv("PROJECT_MEMORY_GET_TIMEOUT_MS", "1500")
    assert get(client, "topic_db").status_code == 200


def test_lookup_abandons_slow_connect_before_it_can_issue_sql(client, service, monkeypatch):
    from threading import Event

    import psycopg2

    from memos.api.handlers import project_retrieval as handler

    monkeypatch.setenv("PROJECT_MEMORY_GET_TIMEOUT_MS", "120")
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    db = service.store.db
    connect = psycopg2.connect
    opening, allow, exited = Event(), Event(), Event()
    original = service.store.get

    def slow_connect(**kwargs):
        opening.set()
        allow.wait(3)
        return connect(**kwargs)

    def read(*args, **kwargs):
        try:
            return original(*args, **kwargs)
        finally:
            exited.set()

    with (
        sql(service.store),
        patch.object(psycopg2, "connect", slow_connect),
        patch.object(service.store, "get", read),
        patch.object(db, "_topics_by_id", wraps=db._topics_by_id) as query,
        patch.object(handler.logger, "warning") as warn,
    ):
        try:
            assert get(client, "topic_db").status_code == 500
            assert opening.is_set()
            assert exited.wait(1)
            query.assert_not_called()
            assert "checkout" in str(warn.call_args_list)
        finally:
            allow.set()
    monkeypatch.setenv("PROJECT_MEMORY_GET_TIMEOUT_MS", "1500")
    assert get(client, "topic_db").status_code == 200


def test_experience_source_submitters_across_queries(client, service):
    with sql(service.store) as cur:
        cur.execute("""
          UPDATE project_entries SET extra = extra || '{"sources":[
            {"conversation_id":"builder","message_id":"u","user_ids":["stored"],"role_id":"speaker"},
            {"episode_id":"ep","message_id":"a","role_id":"another-speaker"},
            {"conversation_id":"builder","message_id":"t"},
            {"conversation_id":"second","message_id":"u","role_id":"unknown-speaker"},
            {"user_ids":[]}
          ]}'::jsonb WHERE id='exp-1';
          INSERT INTO add_jobs (episode_id, space_id, conversation_key, user_id,
                                task_ids, stage, accept_time, organize_result)
          VALUES ('ep','A','builder','first-caller','{job,space-job}',5,now(),
                  '{"task_owners":{"job":{"user_id":"first-caller"},"space-job":{"user_id":"message-submitter"}},
                    "task_ranges":{"job":[1,2],"space-job":[3,3]}}');
        """)
    topics = client.post("/product/get_memory", json={"space_id": "A"}).json()["data"]
    entries = client.post(
        "/product/get_memory", json={"topic_id": "topic_db", "type": "experience"}
    ).json()["data"]
    for experience in (
        topics["topic_detail_list"][0]["experiences"][0],
        get(client, "topic_db").json()["data"]["experiences"][0],
        entries["entry_detail_list"][0],
        get(client, "exp-1").json()["data"],
    ):
        sources = experience["sources"]
        expected = [["stored"], ["message-submitter"], ["first-caller"], [], []]
        assert [source["user_ids"] for source in sources] == expected
        assert all("role_id" not in source and "user_id" not in source for source in sources)
    (hit,) = search(client, "cache", relativity=0).json()["data"]["project_mem"]["experiences"]
    assert [source["user_ids"] for source in hit["sources"]] == expected
    assert [{k: v for k, v in source.items() if k != "user_ids"} for source in hit["sources"]] == [
        {"conversation_id": "builder", "message_id": "u"},
        {"conversation_id": None, "message_id": "a"},
        {"conversation_id": "builder", "message_id": "t"},
        {"conversation_id": "second", "message_id": "u"},
        {"conversation_id": None},
    ]


def test_search_conflict_id_reads_its_own_detail(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE project_entries SET extra='{"subject":[]}' WHERE id='old';
            INSERT INTO project_entries
                (id,topic_ids,space_id,entry_type,status,parent_decision_id,content,chat_time,
                 user_ids,extra,create_time)
            VALUES ('decision_objection','{topic_db}','A','decision',2,'decision-1',
                    'delay release','2025-01-01Z','{reviewer}',
                    '{"source":{"message_id":"u","conversation_id":"builder","quote":"wait"}}',
                    '2025-01-02Z');
        """)
    hits = search(client, "release", relativity=0).json()["data"]["project_mem"]["decisions"]
    assert {hit["id"] for hit in hits} == {"decision-1", "decision_objection"}
    details = {hit["id"]: get(client, hit["id"]).json()["data"] for hit in hits}
    conflict = details["decision_objection"]
    assert conflict["id"] == "decision_objection"
    assert conflict["content"] == "delay release" and conflict["user_ids"] == ["reviewer"]
    assert conflict["status"] == "conflict" and conflict["parent_decision_id"] == "decision-1"
    assert conflict["sources"][0]["message_id"] == "u"
    assert conflict["sources"][0]["quote"] == "wait"
    assert conflict["topic_ids"] == ["topic_db"] and conflict["space_id"] == "A"
    assert "history" not in conflict and "conflicts" not in conflict
    current = details["decision-1"]
    assert current["id"] == "decision-1" and current["content"] == "release now"
    assert current["conflicts"][0]["subject"] is None
    assert current["history"][0]["id"] == "old"
    assert current["history"][0]["subject"] is None
    assert current["conflicts"][0]["id"] == conflict["id"]
    assert current["conflicts"][0]["sources"] == conflict["sources"]
    assert get(client, "old").json()["data"] == current

    created = {"filter": json.dumps({"created_at": "2025-01-02T00:00:00Z"})}
    assert (
        client.get("/product/get_memory/decision_objection", params=created).json()["data"]
        == conflict
    )
    assert client.get("/product/get_memory/decision-1", params=created).status_code == 404
    assert service.store.get(Scope("tenant", ("B",)), conflict["id"]) is None

    # After replacement, the same ID leads to the current decision and its disputed history.
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE project_entries SET parent_decision_id='old' WHERE id='decision_objection';
        """)
    historical = get(client, conflict["id"]).json()["data"]
    assert historical == get(client, "decision-1").json()["data"]
    assert historical["id"] == "decision-1" and "conflicts" not in historical
    assert historical["history"][0]["conflicts"] == current["conflicts"]


def test_decision_reads_keep_each_versions_id_content_and_subject(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE project_entries SET extra='{"subject":"Release date"}' WHERE id='decision-1';
            UPDATE project_entries SET extra='{"subject":"Original date"}' WHERE id='old';
            INSERT INTO project_entries
                (id,topic_ids,space_id,entry_type,status,parent_decision_id,content,chat_time,extra)
            VALUES ('objection','{topic_db}','A','decision',2,'decision-1','wait',now(),
                    '{"subject":"Review deadline"}'),
                   ('prior_objection','{topic_db}','A','decision',2,'old','cancel',now(),
                    '{"subject":"Original scope"}');
            UPDATE project_entries SET extra=extra || '{"sources":[
                {"message_id":"a","user_ids":["alice"]},
                {"type":"confirmation","message_id":"b","user_ids":["bob"]}
            ]}'::jsonb WHERE id IN ('old','objection','prior_objection');
        """)
    (listed,) = client.post(
        "/product/get_memory", json={"topic_id": "topic_db", "type": "decision"}
    ).json()["data"]["entry_detail_list"]
    (in_topic,) = get(client, "topic_db").json()["data"]["decisions"]
    detail = get(client, "decision-1").json()["data"]

    def fields(row):
        return row["id"], row["content"], row["subject"]

    for decision in (listed, in_topic, detail):
        (prior,) = decision["history"]
        assert fields(decision) == ("decision-1", "release now", "Release date")
        assert fields(prior) == ("old", "release later", "Original date")
        assert fields(decision["conflicts"][0]) == ("objection", "wait", "Review deadline")
        assert fields(prior["conflicts"][0]) == ("prior_objection", "cancel", "Original scope")
        for child in (prior, decision["conflicts"][0], prior["conflicts"][0]):
            assert [source["user_ids"] for source in child["sources"]] == [["alice"], ["bob"]]
    assert fields(get(client, "objection").json()["data"]) == fields(detail["conflicts"][0])


def test_unfiled_conflict_cannot_expose_a_pending_parent(service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE topics SET extra='{"created_by_episode_id":"ep"}' WHERE id='topic_db';
            INSERT INTO project_entries
                (id,space_id,entry_type,status,parent_decision_id,content,chat_time)
            VALUES ('decision_pending','A','decision',2,'decision-1','wait',now());
        """)
    scope = Scope("tenant", ("A",))
    assert service.store.get(scope, "decision-1") is None
    assert service.store.get(scope, "decision_pending") is None


def test_decision_history_and_progress_keep_per_message_members(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE project_entries SET extra =
                '{"sources":[{"conversation_id":"builder","message_id":"a","user_ids":["alice","bob"]},
                             {"conversation_id":"builder","message_id":"u","user_ids":["carol"]}]}'
            WHERE id IN ('decision-1','event-1');
            UPDATE project_entries SET extra =
                '{"sources":[{"conversation_id":"builder","message_id":"u","user_ids":["carol"]}],
                  "change_sources":[{"conversation_id":"builder","message_id":"a","user_ids":["alice","bob"]}]}'
            WHERE id='old';
        """)
    topic = get(client, "topic_db").json()["data"]
    ranked = search(client, "release", relativity=0).json()["data"]["project_mem"]
    (latest,) = ranked["decisions"]
    (archived,) = latest["history"]
    assert latest["id"] == "decision-1" and archived["id"] == "old"
    for decision in (
        topic["decisions"][0],
        get(client, "decision-1").json()["data"],
        latest,
    ):
        assert "source" not in decision
        assert [s["user_ids"] for s in decision["sources"]] == [["alice", "bob"], ["carol"]]
        (prior,) = decision["history"]
        assert "change_source" not in prior
        assert prior["sources"][0]["user_ids"] == ["carol"]
        assert prior["change_sources"][0]["user_ids"] == ["alice", "bob"]
    for event in (
        topic["timeline"][0],
        get(client, "event-1").json()["data"],
        ranked["timelines"][0],
    ):
        assert [s["user_ids"] for s in event["sources"]] == [["alice", "bob"], ["carol"]]


@pytest.mark.parametrize("scope", [{"space_id": "A"}, {"topic_id": "topic_db", "type": "decision"}])
def test_project_list_accepts_both_page_size_names(client, scope):
    def page(**pagination):
        response = client.post("/product/get_memory", json={**scope, **pagination})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    assert page(size=1) == page(page_size=1) == page(page_size=1, size=51)


@pytest.mark.parametrize("key", ["size", "page_size"])
def test_personal_list_accepts_page_size_and_keeps_metadata_filter(client, key):
    condition = {"related_id": {"in": ["author"]}}
    with patch(
        "memos.api.handlers.memory_handler.handle_get_memories",
        return_value=GetMemoryResponse(message="Personal lookup", data={}),
    ) as handler:
        response = client.post(
            "/product/get_memory", json={"mem_cube_id": "cube", key: 3, "filter": condition}
        )
    assert response.status_code == 200, response.text
    req = handler.call_args.kwargs["get_mem_req"]
    assert req.page_size == 3 and req.filter == condition


def test_final_detail_envelopes_and_space_pagination(client, service):
    schema = client.get("/openapi.json").json()
    paths = schema["paths"]
    assert [p["name"] for p in paths["/product/get_memory/{memory_id}"]["get"]["parameters"]] == [
        "memory_id",
        "filter",
    ]
    models = schema["components"]["schemas"]
    assert "space_id" not in models["GetMemoryRequest"]["properties"]
    assert set(models["ProjectListRequest"]["properties"]) == {
        "space_id",
        "page",
        "page_size",
        "filter",
    }
    assert set(models["ProjectEntryListRequest"]["properties"]) == {
        "topic_id",
        "type",
        "page",
        "page_size",
        "filter",
    }
    assert "/product/get_message" not in paths
    topic = client.get("/product/get_memory/topic_db").json()["data"]
    assert topic["id"] == "topic_db" and topic["sources"] == [
        {"user_ids": ["author"], "conversation_id": "builder", "agent_id": None}
    ]
    with sql(service.store) as cur:
        cur.execute("SELECT create_time, update_time FROM topics WHERE id='topic_db'")
        created, updated = cur.fetchone()
    assert datetime.fromisoformat(topic["create_time"]) == created
    assert datetime.fromisoformat(topic["update_time"]) == updated
    assert not {"domain", "rank_time", "relativity"} & topic.keys()
    assert "user_labels" not in topic["decisions"][0]
    (experience,) = topic["experiences"]
    assert experience["card"]["why"] == "reuse results"
    assert experience["content"] == "test｜build｜cache" and experience["version"] == 4
    assert set(experience["card"]) == {
        "task",
        "problem",
        "apply_conditions",
        "failed_attempt",
        "apply_steps",
        "why",
        "validation",
        "anchors",
    }
    item = client.get("/product/get_memory/old").json()["data"]
    assert item["id"] == "decision-1" and item["history"]
    assert item["sources"] == [] and "source" not in item
    assert not {"user_labels", "domain", "item_type"} & item.keys()
    filtered = client.post(
        "/product/get_memory",
        json={"space_id": "A", "filter": {"updated_at": updated.isoformat()}},
    ).json()["data"]
    assert filtered["total"] == 1
    with sql(service.store) as cur:
        # Published memory is listed: Add marks a Topic with committed_at once its first
        # Episode is committed, so fixture Topics carry it too.
        cur.execute("""INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,
                          create_time,update_time,extra)
          SELECT 'page-'||n,'A','topic','','',now(),now(),
                 '{"committed_at":"2020-01-01T00:00:00Z"}'::jsonb
          FROM generate_series(1,51) n""")
    all_topics = client.post("/product/get_memory", json={"space_id": "A"}).json()["data"]
    assert set(all_topics) == {"topic_detail_list", "total"}
    assert len(all_topics["topic_detail_list"]) == 10 and all_topics["total"] == 52
    for params in ({"size": 51}, {"page_size": 51}):
        assert (
            client.post("/product/get_memory", json={"space_id": "A", **params}).status_code == 422
        )
    mixed = client.post("/product/get_memory", json={"space_id": "A", "user_id": "u"})
    assert mixed.status_code == 400


def test_grep_and_read_source_authorization_pagination_and_unicode(service):
    store = service.store
    scope = Scope("tenant", ("A",))
    with sql(store) as cur:
        cur.execute("""
          UPDATE messages SET content=repeat('ERR409 ', 20), source_end=140
          WHERE id='row-u';
          INSERT INTO messages(id,project_id,conversation_key,message_id,message_seq,turn_seq,
                               chunk_seq,role,tool_name,tool_call_id,chunk_kind,prefix,source_path,
                               source_start,source_end,content,token_count,chat_time,accept_time,
                               task_id)
          VALUES ('row-t-call','tenant','builder','t',2,1,5,'tool','build','call','tool','',
                  '/tool_calls/0/function/arguments',0,10,'𠮷路径-ERR409',5,now(),now(),'job');
        """)
    assert store.grep_messages(scope, "err409") == {"matches": [], "next_cursor": None}
    body = {"conversation_id": "builder", "pattern": "err409", "ignore_case": True}
    result = store.grep_messages(scope, **body)
    assert len(result["matches"]) == 20
    assert result["matches"][0]["source_ref"]["source_path"] == "/content"
    result = store.grep_messages(scope, **body, cursor=result["next_cursor"])
    assert result["next_cursor"] is None
    ref = result["matches"][1]["source_ref"]
    assert (ref["source_path"], ref["start"], ref["end"]) == (
        "/tool_calls/0/function/arguments",
        4,
        10,
    )
    page = store.read_message(
        scope,
        conversation_key="builder",
        message_id="t",
        source_path=ref["source_path"],
        start=1,
        limit=2,
    )
    assert page["content"] == "路径" and page["next_start"] == 3
    # Space B's Episode covers message_seq 2..4 of the conversation, not u (seq 1).
    assert store.read_message(Scope("tenant", ("B",)), "builder", "u", "/content") is None
    assert store.read_message(Scope("other", ("C",)), "builder", "t", "/content") is None


@pytest.mark.parametrize("embedding", [None, lambda _: Vector(model="fixture", values=[1, 0])])
def test_lexical_survives_unavailable_or_wrong_dimension_embedding(client, service, embedding):
    service.embed = embedding
    with patch.object(service.store.db, "search_episodes_by_embedding") as vector_sql:
        response = search(client).json()
    vector_sql.assert_not_called()
    if embedding is not None:
        assert response["degraded"] == ["vector"]
    data = response["data"]["project_mem"]
    assert data["topics"]
    # Message rows are matched lexically even when the query vector cannot be used.
    assert {hit["message_id"] for hit in data["messages"]} == {"u"}


@pytest.mark.parametrize("embedding", [None, lambda _: Vector(model="fixture", values=[1, 0])])
def test_search_reads_open_episode_rows_without_working_embeddings(client, service, embedding):
    service.embed = embedding
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE messages SET content='前缀𠮷 release plan', source_end=16
            WHERE project_id='tenant' AND conversation_key='builder' AND message_id='u';
            INSERT INTO add_jobs
                (episode_id,space_id,conversation_key,user_id,task_ids,accept_time)
            VALUES ('ep','A','builder','author',ARRAY['job'],now());
            INSERT INTO messages
                (id,project_id,conversation_key,message_id,message_seq,turn_seq,chunk_seq,role,
                 tool_name,tool_call_id,chunk_kind,prefix,source_path,source_start,source_end,
                 content,token_count,attachment,chat_time,accept_time,task_id)
            VALUES ('row-t-attachment','tenant','builder','t',2,1,5,'tool','build','call',
                    'attachment','','/attachments/0/text',8,20,'lanternstamp',1,
                    '{"part_index":0,"type":"file","status":"done"}',now(),now(),'job');
        """)

    response = search(client, space_ids=["A", "B"])
    assert response.status_code == 200
    messages = response.json()["data"]["project_mem"]["messages"]
    assert {(hit["conversation_id"], hit["message_id"]): hit["content"] for hit in messages} == {
        ("builder", "u"): "前缀𠮷 release plan",
        ("second", "u"): "release release release",
        ("builder", "x"): "hidden release",
    }
    for query, content in (("ERR409", "verbose output ERR409"), ("lanternstamp", "lanternstamp")):
        response = search(client, query=query, memory_limit_number=1)
        assert response.status_code == 200
        [hit] = response.json()["data"]["project_mem"]["messages"]
        assert (hit["message_id"], hit["content"]) == ("t", content)
    # Space B's partial Episode covers builder messages 2..4, so only x is visible there.
    response = search(client, space_ids="B")
    assert response.status_code == 200
    assert [hit["message_id"] for hit in response.json()["data"]["project_mem"]["messages"]] == [
        "x"
    ]
    # Like Topic reads, message rows follow the requested Spaces, so C only shows its own
    # project's row and never the tenant's.
    response = search(client, space_ids="C")
    assert response.status_code == 200
    assert [
        (hit["conversation_id"], hit["content"])
        for hit in response.json()["data"]["project_mem"]["messages"]
    ] == [("builder", "foreign release")]


def test_tenant_clear_and_partial_scope(client, service):
    assert search(client, space_ids=["A", "C"]).status_code == 200
    assert search(client, space_ids=["A", "missing"]).status_code == 404
    with sql(service.store) as cur:
        # clear_space stamps clear_time, drops the Topics and the Episodes that granted reads.
        cur.execute("UPDATE spaces SET clear_time=clock_timestamp() WHERE id='A'")
        cur.execute("DELETE FROM topics WHERE space_id='A'")
        cur.execute("DELETE FROM episodes WHERE space_id='A'")
    data = search(client).json()["data"]
    assert all(not hits for hits in data["project_mem"].values())
    assert get(client, "topic_db").json()["data"] == {}


def test_unfiled_candidate_limit_is_per_space_and_lane(service):
    with sql(service.store) as cur:
        cur.execute(
            """INSERT INTO project_entries
               (id, space_id,topic_ids,entry_type,content,chat_time,embedding,extra)
               SELECT 'cap_' || bucket || '_' || n, space_id,topics,'timeline',
                      'captest item ' || n, now() - n * interval '1 second', %s::vector,
                      jsonb_build_object('episode_id', bucket || '_' || n)
               FROM (VALUES ('filed', 'A', ARRAY['topic_db']),
                            ('first', 'A', '{}'::text[]),
                            ('second', 'empty', '{}'::text[])) AS groups(bucket,space_id,topics)
               CROSS JOIN generate_series(1,31) n""",
            (VECTOR.values,),
        )

    # Inspect both candidate lists before the final root cut and the six-entry projection.
    for limit, expected in [(1, 6), (6, 6), (9, 9), (30, 30)]:
        state = ChannelRead(time.monotonic() + budget(1), VECTOR, ranking=[])
        _, partial = service.store.recall(
            Scope("tenant", ("A", "empty")), "captest", state, None, limit
        )
        assert not partial
        candidates = [c for c in state.ranking if c.key.startswith("cap_")]
        for lane in ("text", "vector"):
            assert {c.key for c in candidates if lane in c.signals} == {
                f"cap_{bucket}_{n}"
                for bucket, size in (("filed", 6), ("first", expected), ("second", expected))
                for n in range(1, size + 1)
            }


def test_unfiled_search_hits_have_detail_without_a_topic(client, service):
    with sql(service.store) as cur:
        cur.execute("UPDATE project_entries SET topic_ids = '{}'")
    project = search(client, "release", relativity=0).json()["data"]["project_mem"]
    decision = next(hit for hit in project["decisions"] if hit["id"] == "decision-1")
    assert decision["topic_ids"] == []
    detail = get(client, decision["id"]).json()["data"]
    assert detail["id"] == decision["id"]
    assert detail["subject"] is None
    assert detail["topic_ids"] == [] and detail["space_id"] == "A"
    assert not detail.get("topic_name")
    assert detail["history"][0]["content"] == "release later"
    assert get(client, "old").json()["data"] == detail
    response = client.get("/product/get_memory/decision-1", params={"filter": "{}"})
    assert response.status_code == 200 and response.json()["data"] == detail
    experience = get(client, "exp-1").json()["data"]
    assert experience["topic_ids"] == [] and experience["card"]["apply_steps"] == "cache"
    assert experience["version"] == 4
    event = get(client, "event-1").json()["data"]
    assert event["topic_ids"] == [] and event["content"] == "release complete"


def test_read_and_list_contract(client, service):
    with sql(service.store) as cur:
        cur.execute(
            "UPDATE topics SET create_time='2020-01-01T05:00:00Z', "
            "update_time='2020-01-02T05:00:00Z'"
        )
    project = search(client).json()["data"]["project_mem"]
    (topic,) = project["topics"]
    (decision,) = project["decisions"]
    (archived,) = decision["history"]
    assert (decision["id"], topic["id"]) == ("decision-1", "topic_db")
    assert decision["topic_ids"] == [topic["id"]]
    (timeline,) = project["timelines"]
    assert set(timeline) == {
        "id",
        "topic_ids",
        "space_id",
        "content",
        "create_time",
        "chat_time",
        "user_ids",
        "sources",
        "relativity",
    }
    assert archived["id"] == "old" and archived["reason"] is None
    detail = get(client, "topic_db").json()["data"]
    assert detail["experiences"][0]["card"]["apply_steps"] == "cache"
    listing = client.post(
        "/product/get_memory",
        json={
            "space_id": "A",
            "filter": {
                "and": [{"created_at": {"gte": "2020-01-01"}}, {"updated_at": {"lt": "2020-01-03"}}]
            },
        },
    ).json()["data"]
    assert listing["total"] == 1 and listing["topic_detail_list"][0]["id"] == "topic_db"
    assert listing["topic_detail_list"][0]["sources"]
    assert (
        client.post(
            "/product/get_memory", json={"space_id": "A", "filter": {"bogus": 1}}
        ).status_code
        == 400
    )
    assert "history" not in listing["topic_detail_list"][0]["decisions"][0]
    page = client.post(
        "/product/get_memory", json={"topic_id": "topic_db", "type": "decision"}
    ).json()["data"]
    assert page["total"] == 1 and page["entry_detail_list"][0]["history"]
    assert search(client, views=["trajectory"]).status_code == 400


def test_conversation_reads_go_through_episode_grants(client, service):
    removed = client.post(
        "/product/get_message", json={"conversation_id": "builder", "space_id": "A"}
    )
    assert removed.status_code == 404
    scope = Scope("tenant", ("A",))
    page = service.store.read_message(scope, "builder", "u", "/content")
    assert page["content"] == "release plan" and page["next_start"] is None
    found = service.store.grep_messages(scope, "release")["matches"]
    # x (seq 4) lies outside Space A's Episodes; second/u is granted by ep2.
    assert {(m["conversation_key"], m["source_ref"]["message_id"]) for m in found} == {
        ("builder", "u"),
        ("second", "u"),
    }


def test_timeout_in_personal_recall_keeps_project_results(client):
    from memos.api.routers import server_router

    def slow_personal(_):
        time.sleep(0.7)
        return SearchResponse(message="ok", data={})

    with patch.object(
        server_router.search_handler, "handle_search_memories", side_effect=slow_personal
    ):
        data = search(client, views=["project", "detail_factual"]).json()["data"]
        assert data["text_mem"] == [] and data["project_mem"]["topics"]


def test_lifespan_reuses_the_shared_database(service):
    from memos.api.handlers.project_retrieval import project_retrieval_lifespan

    app = FastAPI()
    with project_retrieval_lifespan(app, {"project_db": service.store.db}):
        assert app.state.project_retrieval.store.db is service.store.db


def test_serial_episode_reads_share_a_snapshot(service, monkeypatch):
    """A commit between text and vector SQL must not change the second read's view."""
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "20")
    store = service.store
    text = store.db.search_episodes_by_fulltext
    vector = store.db.search_episodes_by_embedding
    backends = []

    def lexical(cur, *args, **kwargs):
        backends.append(("text", cur.connection.get_backend_pid()))
        hits = text(cur, *args, **kwargs)
        with sql(store) as writer:
            writer.execute("UPDATE episodes SET episode_summary='changed' WHERE id='ep'")
        return hits

    def semantic(cur, *args, **kwargs):
        backends.append(("vector", cur.connection.get_backend_pid()))
        return vector(cur, *args, **kwargs)

    monkeypatch.setattr(store.db, "search_episodes_by_fulltext", lexical)
    monkeypatch.setattr(store.db, "search_episodes_by_embedding", semantic)
    (hit,) = store.search_episodes(Scope("tenant", ("A",)), "release", VECTOR, 5, 0)
    assert [name for name, _ in backends] == ["text", "vector"]
    assert backends[0][1] == backends[1][1]
    assert hit["relativity"] == 1.0
    assert hit["content"] == "release summary"


def test_statement_timeout_preserves_other_reads_on_the_same_connection(service, monkeypatch):
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    store = service.store
    vector = store.db.search_episodes_by_embedding
    connections = []

    def stalled(cur, *args, **kwargs):
        connections.append(cur.connection)
        cur.execute("SELECT pg_sleep(1)")

    def semantic(cur, *args, **kwargs):
        connections.append(cur.connection)
        return vector(cur, *args, **kwargs)

    monkeypatch.setattr(store.db, "search_episodes_by_fulltext", stalled)
    monkeypatch.setattr(store.db, "search_episodes_by_embedding", semantic)
    (hit,) = store.search_episodes(Scope("tenant", ("A",)), "release", VECTOR, 5, 0)
    assert len(connections) == 2 and connections[0] is connections[1]
    assert hit["content"] == "release summary"


def test_project_search_latency(client, service):
    """In-process HTTP p95 for 10,000 topic headers with a deterministic query vector."""
    with sql(service.store) as cur:
        # The request's SQL timeout does not apply to building the benchmark fixture.
        cur.execute("SET LOCAL statement_timeout=0")
        cur.execute("""INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,
                          create_time,update_time,embedding)
                       SELECT 'bench-'||n, 'A','bench-'||n,'bench','',now(),now(),
                              ARRAY[0,1,n/10000.0]::vector
                       FROM generate_series(1,10000) n""")
        cur.execute("ANALYZE topics")
    samples = []
    for _ in range(51):
        start = time.perf_counter()
        data = search(client).json()["data"]
        samples.append((time.perf_counter() - start) * 1000)
        assert data["project_mem"]["messages"]
        assert data["project_mem"]["topics"][0]["id"] == "topic_db"
    p95 = sorted(samples[1:])[47]
    print(f"Project HTTP search (10,000 topics): p95 {p95:.1f} ms")
    # A shared remote database pays a network round trip per query: the same scale that
    # widens the retrieval budget widens this bound, so it still catches real regressions.
    assert p95 <= budget(500)


def test_mixed_request_preserves_core_result_buckets_and_personal_id_fallback(client):
    from memos.api.routers import server_router

    handler = server_router.search_handler
    cube = Mock()
    cube.search_memories.return_value = {
        "text_mem": [
            {
                "cube_id": "me",
                "memories": [
                    {
                        "id": "personal",
                        "memory": "release notes",
                        "metadata": {"relativity": 1, "memory_type": "WorkingMemory"},
                    }
                ],
            }
        ],
        "pref_mem": [
            {
                "cube_id": "me",
                "memories": [
                    {"id": "pref", "memory": "short reports", "metadata": {"relativity": 1}}
                ],
            }
        ],
    }
    with (
        patch.object(handler, "_build_cube_view", return_value=cube),
        patch.object(
            handler, "_apply_relativity_threshold", wraps=handler._apply_relativity_threshold
        ) as threshold,
    ):
        data = search(
            client,
            views=["project", "detail_factual", "preference"],
            dedup="no",
            relativity=0,
        ).json()["data"]
    assert [m["id"] for m in threshold.call_args.args[0]["project_mem"][0]["memories"]] == [
        "topic_db"
    ]
    assert data["text_mem"] == cube.search_memories.return_value["text_mem"]
    assert data["pref_mem"] == cube.search_memories.return_value["pref_mem"]
    assert set(data) == {"text_mem", "pref_mem", "project_mem"}
    assert any(row["id"] == "topic_db" for row in data["project_mem"]["topics"])
    with patch.object(
        server_router.handlers.memory_handler,
        "handle_get_memory",
        return_value={"code": 200, "message": "ok", "data": {"id": "personal"}},
    ) as personal:
        assert client.get("/product/get_memory/personal").json()["data"] == {"id": "personal"}
        personal.assert_called_once()


def test_topic_current_session_boost_threshold_and_page_bounds(client, service):
    service.embed = None
    with sql(service.store) as cur:
        cur.execute("""INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,
                          conversation_ids,create_time,update_time,extra)
                       SELECT 't-'||n,'A','repair','', '',
                              CASE WHEN n=29 THEN '{builder}'::text[] ELSE '{}'::text[] END,
                              now(), now(), '{"committed_at":"2020-01-01T00:00:00Z"}'::jsonb
                       FROM generate_series(1,29) n""")

    def items(**kwargs):
        return search(client, "repair", **kwargs).json()["data"]["project_mem"]["topics"]

    hits = items(memory_limit_number=30)
    assert len(hits) == 29 and hits[0]["id"] == "t-29"
    assert len(items()) == 10
    assert [h["id"] for h in items(relativity=0.55)] == ["t-29"]
    page = client.post("/product/get_memory", json={"space_id": "A", "page": 50, "size": 1}).json()[
        "data"
    ]
    assert page["total"] == 30 and page["topic_detail_list"] == []


def test_project_tool_input_survives_api_validation():
    from memos.api.product_models import APIADDRequest

    call = {"id": "call_1", "type": "function", "function": {"name": "run", "arguments": "{}"}}
    req = APIADDRequest(
        user_id="u",
        space_ids=["A"],
        allow_memory_view=["project"],
        messages=[
            {
                "message_id": "msg_7",
                "role": "tool",
                "tool_call_id": "call_1",
                "tool_calls": [call],
                "content": "success",
            }
        ],
    )
    assert req.model_dump()["messages"][0]["tool_calls"] == [call]


def test_topic_preview_caps_each_type_and_paginates_entries(client, service):
    with sql(service.store) as cur:
        cur.execute("""INSERT INTO project_entries(id,topic_ids,space_id,entry_type,content,chat_time,update_time,extra)
                       SELECT kind||n, ARRAY['topic_db'], 'A', kind, kind||' entry '||n, now()+n*interval '1 day',
                              now()+(8-n)*interval '1 day',
                              CASE WHEN kind='experience' THEN (SELECT extra FROM project_entries WHERE id='exp-1') ELSE '{}'::jsonb END
                       FROM unnest(ARRAY['decision','experience','timeline']) kind,generate_series(1,7) n;
                       UPDATE project_entries SET chat_time = now() + interval '7 days',
                           user_ids = CASE WHEN id='decision7' THEN ARRAY['a','b'] ELSE ARRAY['a'] END
                       WHERE id IN ('decision6', 'decision7');""")
    topic = client.post("/product/get_memory", json={"space_id": "A"}).json()["data"][
        "topic_detail_list"
    ][0]
    for kind, field in (
        ("decision", "decisions"),
        ("experience", "experiences"),
        ("timeline", "timeline"),
    ):
        expected = (6, 7, 5, 4, 3) if kind == "decision" else (7, 6, 5, 4, 3)
        assert [r["id"] for r in topic[field]] == [f"{kind}{n}" for n in expected]
        page = client.post(
            "/product/get_memory", json={"topic_id": "topic_db", "type": kind, "page": 2, "size": 3}
        ).json()["data"]
        assert page["total"] == 8
        assert [r["id"] for r in page["entry_detail_list"]] == [f"{kind}{n}" for n in (4, 3, 2)]
    assert (
        client.post(
            "/product/get_memory", json={"topic_id": "topic_db", "type": "decision", "size": 51}
        ).status_code
        == 422
    )


@pytest.mark.parametrize(
    "params",
    [
        {"space_id": "A", "size": 0},
        {"space_id": "A", "topic_id": "topic_db", "type": "decision"},
        {"topic_id": "topic_db"},
    ],
)
def test_invalid_listing_does_not_fall_through_to_personal_memory(client, params):
    assert client.post("/product/get_memory", json=params).status_code == 422


@pytest.mark.parametrize("kind", ["decision", "experience", "timeline"])
def test_entry_list_time_filter_and_direct_detail(client, kind):
    body = {"topic_id": "topic_db", "type": kind}
    before = {"updated_at": {"lt": "2000-01-01"}}
    after = {"created_at": {"gte": "2000-01-01"}}

    def page(filters):
        response = client.post("/product/get_memory", json={**body, "filter": filters})
        assert response.status_code == 200
        return response.json()["data"]

    assert page({"and": [after, before]}) == {"total": 0, "entry_detail_list": []}
    result = page({"and": [after, {"or": [before, after]}]})
    assert result["total"] == 1
    (entry,) = result["entry_detail_list"]
    assert "user_labels" not in entry
    assert get(client, entry["id"]).json()["data"] == {
        **entry,
        "topic_ids": ["topic_db"],
        "space_id": "A",
        "topic_name": "release",
    }


@pytest.mark.parametrize("scope", [{"space_id": "A"}, {"topic_id": "topic_db", "type": "decision"}])
@pytest.mark.parametrize(
    "invalid",
    [
        {"related_id": "author"},
        {"create_time": {"gte": "2020-01-01"}},
        {"or": [{"domain": "dev"}]},
        {"and": "invalid"},
        {"updated_at": {"in": []}},
        {"related_id": {"in": ["author"]}},
        {"or": [{"created_at": "2019-01-01"}, {"related_id": "author"}]},
        {"and": [{"created_at": {"gte": "yesterday"}}]},
    ],
)
def test_invalid_project_time_filter(client, scope, invalid):
    response = client.post("/product/get_memory", json={**scope, "filter": invalid})
    assert response.status_code == 400
    assert response.json()["reason"] == "INVALID_FILTER"


def test_project_search_time_window(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE topics SET create_time='2021-01-01Z', update_time='2021-02-01Z';
            UPDATE project_entries SET create_time='2021-01-01Z', update_time='2021-02-01Z';
            UPDATE messages SET create_time='2021-01-01Z', update_time='2021-02-01Z',
                                embedding='[1,0,0]';
            UPDATE episodes SET create_time='2021-01-01Z',
                                first_chat_time='2021-01-01Z', last_chat_time='2021-02-01Z';
        """)

    def hits(condition):
        response = search(client, filter=condition)
        assert response.status_code == 200, response.text
        return response.json()["data"]["project_mem"]

    matched = hits({"and": [{"created_at": {"lt": "2021-02-01"}}, {"updated_at": "2021-02-01"}]})
    assert [row["id"] for row in matched["topics"]] == ["topic_db"]
    assert matched["decisions"] and matched["messages"] and matched["episodes"]
    for condition in (
        {"created_at": {"gte": "2021-02-01"}},
        {"or": [{"updated_at": {"gt": "2021-02-01"}}, {"updated_at": {"lt": "2021-02-01"}}]},
    ):
        assert not any(hits(condition).values())


def test_project_filter_uses_the_returned_decision_and_message_timestamps(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE topics SET update_time='2021-02-01Z';
            UPDATE project_entries SET update_time='2021-02-01Z';
            UPDATE project_entries SET update_time='2020-01-01Z' WHERE id='decision-1';
            UPDATE messages SET update_time='2020-01-01Z';
        """)
    condition = {"project": {"and": [{"updated_at": {"gte": "2021-02-01"}}]}}
    result = search(client, filter=condition).json()["data"]["project_mem"]
    assert [row["id"] for row in result["topics"]] == ["topic_db"]
    assert result["timelines"]
    assert not result["decisions"] and not result["messages"]


def test_project_search_rejects_unsupported_filter(client):
    response = search(client, filter={"and": [{"related_id": "fixture"}]})
    assert response.status_code == 400
    assert response.json()["reason"] == "INVALID_FILTER"


@pytest.mark.parametrize("semantic", [False, True])
def test_project_search_does_not_filter_entries_by_parent_topic(client, service, semantic):
    if not semantic:
        service.embed = None
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE topics SET create_time='2020-01-01Z', update_time='2020-02-01Z';
            UPDATE project_entries SET create_time='2021-01-01Z', update_time='2021-02-01Z',
                content='release ' || content, embedding='[1,0,0]' WHERE parent_decision_id IS NULL;
            UPDATE project_entries SET create_time='2019-01-01Z' WHERE id='old';
        """)
    response = search(
        client,
        query="lemniscate" if semantic else "release",
        filter={
            "and": [
                {"created_at": {"gte": "2021-01-01T00:00:00Z"}},
                {"updated_at": "2021-02-01T00:00:00Z"},
            ]
        },
    )
    assert response.status_code == 200, response.text
    result = response.json()["data"]["project_mem"]
    assert result["topics"] == []
    (current,) = result["decisions"]
    (prior,) = current["history"]
    assert current["id"] == "decision-1" and prior["id"] == "old"
    assert prior["create_time"].startswith("2019-")
    assert [row["id"] for row in result["experiences"]] == ["exp-1"]
    assert [row["id"] for row in result["timelines"]] == ["event-1"]


def test_project_detail_and_topic_list_filter_only_the_returned_object(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE topics SET create_time='2021-01-01Z', update_time='2021-02-01Z';
            UPDATE project_entries SET create_time='2019-01-01Z', update_time='2019-02-01Z';
        """)
    topic_time = {
        "and": [{"created_at": "2021-01-01T00:00:00Z"}, {"updated_at": "2021-02-01T00:00:00Z"}]
    }
    entry_time = {"created_at": "2019-01-01T00:00:00Z"}

    def detail(memory_id, condition):
        return client.get(
            f"/product/get_memory/{memory_id}", params={"filter": json.dumps(condition)}
        )

    topic = detail("topic_db", topic_time)
    assert topic.status_code == 200, topic.text
    assert topic.json()["data"] == get(client, "topic_db").json()["data"]
    assert topic.json()["data"]["decisions"][0]["id"] == "decision-1"
    assert detail("topic_db", entry_time).status_code == 404
    assert detail("decision-1", topic_time).status_code == 404
    decision = detail("decision-1", entry_time)
    assert decision.status_code == 200, decision.text
    assert decision.json()["data"] == get(client, "decision-1").json()["data"]
    assert detail("topic_db", {"other": "unexpected"}).json()["reason"] == "INVALID_FILTER"

    page = client.post("/product/get_memory", json={"space_id": "A", "filter": topic_time})
    assert page.status_code == 200, page.text
    (preview,) = page.json()["data"]["topic_detail_list"]
    assert preview["decisions"][0]["id"] == "decision-1"
    for field in ("create_time", "update_time"):
        assert preview[field] == topic.json()["data"][field]


def test_topic_and_decision_reads_return_update_times_and_decision_subject(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE topics SET update_time='2021-05-03T01:02:03.123456Z';
            UPDATE project_entries SET update_time='2021-05-04T01:02:03.654321Z',
                extra='{"subject":"Release schedule"}'
            WHERE id='decision-1';
        """)
    topic = get(client, "topic_db").json()["data"]
    decision = get(client, "decision-1").json()["data"]
    decision_page = client.post(
        "/product/get_memory", json={"topic_id": "topic_db", "type": "decision"}
    ).json()["data"]["entry_detail_list"]
    preview = client.post("/product/get_memory", json={"space_id": "A"}).json()["data"][
        "topic_detail_list"
    ][0]
    for view in (topic, preview):
        assert datetime.fromisoformat(view["update_time"]) == datetime.fromisoformat(
            "2021-05-03T01:02:03.123456Z"
        )
    for view in (decision, topic["decisions"][0], preview["decisions"][0], decision_page[0]):
        assert view["id"] == "decision-1"
        assert view["subject"] == "Release schedule"
        assert view["content"] == "release now"
        assert datetime.fromisoformat(view["update_time"]) == datetime.fromisoformat(
            "2021-05-04T01:02:03.654321Z"
        )
    assert "subject" not in topic["experiences"][0] and "subject" not in topic["timeline"][0]
    (hit,) = search(client, "release", relativity=0).json()["data"]["project_mem"]["decisions"]
    assert "subject" not in hit


def test_timeline_hides_synthetic_and_repeated_facts_before_ranking(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE project_entries SET extra='{"episode_id":"ep"}' WHERE id='event-1';
            INSERT INTO project_entries(id, topic_ids, space_id, entry_type, content, chat_time, extra, embedding)
            VALUES ('derived', '{topic_db}', 'A', 'timeline', 'User 新增结论「release now」',
                    now(), '{"derived_from":"decision-1"}', '[1,0,0]'),
                   ('copy', '{topic_db}', 'A', 'timeline', 'release   now。',
                    now(), '{}', '[1,0,0]'),
                   ('repeat', '{topic_db}', 'A', 'timeline', 'release complete.',
                    now()+interval '1 hour', '{"episode_id":"ep"}', '[1,0,0]');
        """)
    topic = get(client, "topic_db").json()["data"]
    preview = client.post("/product/get_memory", json={"space_id": "A"}).json()["data"][
        "topic_detail_list"
    ][0]
    page = client.post(
        "/product/get_memory", json={"topic_id": "topic_db", "type": "timeline", "size": 1}
    ).json()["data"]
    ranked = search(client).json()["data"]["project_mem"]
    for items in (
        topic["timeline"],
        preview["timeline"],
        page["entry_detail_list"],
        ranked["timelines"],
    ):
        assert [item["id"] for item in items] == ["event-1"]
    assert page["total"] == 1
    assert topic["decisions"][0]["id"] == "decision-1"
    for hidden in ("derived", "copy", "repeat"):
        assert get(client, hidden).json()["data"] == {}
    with sql(service.store) as cur:
        cur.execute("SELECT count(*) FROM project_entries WHERE entry_type='timeline'")
        assert cur.fetchone()[0] == 4


def test_timeline_search_separates_creation_and_message_times(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE project_entries SET create_time='2026-12-12T12:00:00Z',
                chat_time='2026-12-01T08:00:00+08:00'
            WHERE id IN ('event-1', 'decision-1');
        """)
    project = search(client).json()["data"]["project_mem"]
    (event,) = project["timelines"]
    assert event["content"] == "release complete"
    assert datetime.fromisoformat(event["create_time"]) == datetime.fromisoformat(
        "2026-12-12T12:00:00Z"
    )
    assert datetime.fromisoformat(event["chat_time"]) == datetime.fromisoformat(
        "2026-12-01T00:00:00Z"
    )
    assert datetime.fromisoformat(project["decisions"][0]["create_time"]) == datetime.fromisoformat(
        "2026-12-12T12:00:00Z"
    )
    assert get(client, "event-1").json()["data"]["time"] == event["chat_time"]


@pytest.mark.parametrize("filed", [True, False])
def test_timeline_search_filters_on_returned_create_time(client, service, filed):
    created = "2026-12-17T13:20:51.949192+08:00"
    reported = "2026-12-17T06:19:50+08:00"
    with sql(service.store) as cur:
        cur.execute(
            """UPDATE project_entries SET create_time=%s, chat_time=%s, topic_ids=%s
               WHERE id='event-1'""",
            (created, reported, ["topic_db"] if filed else []),
        )

    def timelines(**bounds):
        response = search(client, filter={"project": {"and": [{"created_at": bounds}]}})
        assert response.status_code == 200, response.text
        return response.json()["data"]["project_mem"]["timelines"]

    (event,) = timelines(gt="2026-12-17T05:20:51Z", lt="2026-12-17T05:20:52Z")
    assert datetime.fromisoformat(event["create_time"]) == datetime.fromisoformat(created)
    assert datetime.fromisoformat(event["chat_time"]) == datetime.fromisoformat(reported)
    assert timelines(gte=created, lte=created) == [event]
    assert timelines(eq=created) == [event]
    assert not timelines(lt=created)
    assert not timelines(gt=created)


@pytest.mark.parametrize("filed", [True, False])
def test_current_decision_survives_higher_scoring_reports(client, service, filed):
    with sql(service.store) as cur:
        cur.execute(
            """
            INSERT INTO project_entries(id, topic_ids, space_id, entry_type, content, chat_time)
            SELECT 'event-' || n, %s, 'A', 'timeline',
                   'export export export link 24 hours ' || n, now()
            FROM generate_series(2, 8) n;
            INSERT INTO project_entries(id, topic_ids, space_id, entry_type, content, chat_time)
            VALUES ('rule', %s, 'A','decision','export link valid for 2 hours',now()),
                   ('other', %s, 'A','decision','unrelated rule',now());
        """,
            ([["topic_db"] if filed else []] * 3),
        )
    project = search(client, "export", memory_limit_number=1, relativity=0.4).json()["data"][
        "project_mem"
    ]
    assert [d["id"] for d in project["decisions"]] == ["rule"]
    if filed:
        assert len(project["timelines"]) == 5
        assert project["decisions"][0]["relativity"] < project["timelines"][0]["relativity"]
    assert not search(client, "export", memory_limit_number=1, relativity=0.6).json()["data"][
        "project_mem"
    ]["decisions"]
    strong = search(client, "export", memory_limit_number=6, relativity=0.6).json()["data"][
        "project_mem"
    ]
    assert len(strong["timelines"]) == 6


def test_distinct_repeated_milestones_keep_source_order_across_reads(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE project_entries SET chat_time='2020-01-01Z' WHERE id='event-1';
            INSERT INTO project_entries(id,topic_ids,space_id,entry_type,content,chat_time,extra)
            SELECT id, '{topic_db}', 'A', 'timeline', txt, '2026-12-01Z',
                jsonb_build_object('episode_id','ep', 'conversation_id','session',
                    'message_seq', seq, 'source_refs', jsonb_build_array(
                    jsonb_build_object('message_id', 'm'||seq, 'source_path','/content',
                                       'start',pos, 'end',pos+10)))
            FROM (VALUES ('z-first','rollout paused',2,0),
                         ('b-second','rollout resumed',2,18),
                         ('a-third','rollout paused',10,0)) AS v(id,txt,seq,pos)
        """)
    expected = ["z-first", "b-second", "a-third"]
    detail = get(client, "topic_db").json()["data"]
    assert [r["id"] for r in detail["timeline"]] == ["event-1", *expected]
    preview = client.post("/product/get_memory", json={"space_id": "A"}).json()["data"]
    assert [r["id"] for r in preview["topic_detail_list"][0]["timeline"]] == [*expected, "event-1"]
    for page, expected_id in enumerate(expected, start=1):
        result = client.post(
            "/product/get_memory",
            json={"topic_id": "topic_db", "type": "timeline", "size": 1, "page": page},
        ).json()["data"]
        assert result["total"] == 4
        assert result["entry_detail_list"][0]["id"] == expected_id
    hits = search(client, "rollout").json()["data"]["project_mem"]["timelines"]
    assert [r["id"] for r in hits] == expected


def test_report_score_ties_do_not_hide_latest_change_at_topic_limit(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            INSERT INTO project_entries(id,topic_ids,space_id,entry_type,content,chat_time)
            SELECT 'milestone-'||n, '{topic_db}', 'A', 'timeline', 'rollout step '||n,
                   '2026-12-01Z'::timestamptz + n * interval '1 day'
            FROM generate_series(1, 7) n
        """)
    hits = search(client, "rollout").json()["data"]["project_mem"]["timelines"]
    assert len(hits) == 6
    assert {r["id"] for r in hits} == {f"milestone-{n}" for n in range(2, 8)}


def test_legacy_timeline_ties_keep_id_order_without_source_positions(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            INSERT INTO project_entries(id,topic_ids,space_id,entry_type,content,chat_time,extra)
            VALUES ('old-1','{topic_db}','A','timeline','deploy paused','2020-01-01Z',
                    '{"conversation_id":"z"}'),
                   ('old-2','{topic_db}','A','timeline','deploy resumed','2020-01-01Z',
                    '{"conversation_id":"a"}')
        """)
    timeline = get(client, "topic_db").json()["data"]["timeline"]
    assert [r["id"] for r in timeline if r["id"].startswith("old-")] == ["old-1", "old-2"]


def test_schema_removed_if_retrieval_setup_fails():
    dsn = os.getenv("PG_TEST_DSN") or os.getenv("MEMOS_TEST_PROJECT_DSN")
    if not dsn:
        pytest.skip("Set PG_TEST_DSN to test schema cleanup")
    import psycopg2

    schema_id = uuid4()
    with (
        patch(__name__ + ".uuid4", return_value=schema_id),
        patch(__name__ + ".project_db_on", side_effect=ValueError("connection setup")),
        pytest.raises(ValueError, match="connection setup"),
    ):
        next(service.__wrapped__())
    with closing(psycopg2.connect(dsn)) as conn, conn.cursor() as cur:
        cur.execute("SELECT to_regnamespace(%s)", ("read_" + schema_id.hex,))
        assert cur.fetchone()[0] is None


def test_empty_project_skips_embedding_but_validates_every_space(client, service):
    embed = Mock(return_value=VECTOR)
    service.embed = embed
    result = search(client, space_ids=["empty", "empty"]).json()["data"]
    assert not any(result["project_mem"].values())
    assert "degraded" not in result
    assert search(client, space_ids=["empty", "missing"]).status_code == 404
    embed.assert_not_called()
    assert search(client, space_ids=["empty", "B"]).json()["data"]["project_mem"]["messages"]
    embed.assert_called_once()
    with sql(service.store) as cur:
        cur.execute("""INSERT INTO project_entries(id,topic_ids,space_id,entry_type,content,chat_time,extra)
          VALUES ('solo','{}','empty','decision','release now',now(),'{}')""")
    assert search(client, space_ids=["empty"]).json()["data"]["project_mem"]["decisions"]
    assert embed.call_count == 2


def test_project_groups_overlap_and_use_one_snapshot(service, monkeypatch):
    from threading import Event

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "20")
    store = service.store
    text = store.db.search_topics_by_fulltext
    vector = store.db.search_topics_by_embedding
    changed, reading = Event(), Event()
    backends = {}

    def lexical(cur, *args, **kwargs):
        backends["text"] = cur.connection.get_backend_pid()
        rows = text(cur, *args, **kwargs)
        with sql(store) as writer:
            writer.execute("UPDATE topics SET topic_name='changed' WHERE id='topic_db'")
        changed.set()
        assert reading.wait(2)
        return rows

    def semantic(cur, *args, **kwargs):
        backends["vector"] = cur.connection.get_backend_pid()
        assert changed.wait(2)
        rows = vector(cur, *args, **kwargs)
        reading.set()
        assert rows[0].topic.topic_name == "release"
        return rows

    monkeypatch.setattr(store.db, "search_topics_by_fulltext", lexical)
    monkeypatch.setattr(store.db, "search_topics_by_embedding", semantic)
    hits, partial = store.recall(Scope("tenant", ("A",)), "release", VECTOR, None, 5)
    assert hits and not partial
    assert backends["text"] != backends["vector"]


def test_snapshot_import_failure_uses_original_transaction(service, monkeypatch):
    from memos.project_memory import store as module

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "20")
    recall = service.store.recall
    args = (Scope("tenant", ("A",)), "release", VECTOR, None, 5)
    expected = recall(*args)
    execute = module.execute_search
    attempted = []

    def fail_import(cur, operation, statement, params=None):
        if operation == "import_snapshot":
            attempted.append(operation)
            params = ("missing-snapshot",)
        return execute(cur, operation, statement, params)

    monkeypatch.setattr(module, "execute_search", fail_import)
    assert recall(*args) == expected
    assert attempted == ["import_snapshot"]


@pytest.mark.parametrize("count", [5, 20])
def test_multi_space_inventory_query_with_saturated_document_topics(client, service, count):
    """Same five rules per space, only the query changes. The embedder is a fixed fixture."""
    spaces = [f"shop-{n}" for n in range(count)]
    with sql(service.store) as cur:
        cur.execute(
            """
            INSERT INTO spaces(id, project_id, space_name)
            SELECT id, 'tenant', id FROM unnest(%s::text[]) id;
            INSERT INTO topics(id, space_id, topic_name, topic_summary, topic_description, embedding)
            SELECT id || '-' || n, id,
                   CASE WHEN id = 'shop-0' AND n = 1 THEN 'inventory hold'
                        ELSE repeat('retain ', 16) || 'documents' END, '', '',
                   ARRAY[1.0, CASE WHEN id = 'shop-0' AND n = 1 THEN 0.5 ELSE 1.6 END, 0.0]::real[]::vector
            FROM unnest(%s::text[]) id CROSS JOIN generate_series(1, 5) n;
            INSERT INTO project_entries(id, topic_ids, space_id, entry_type, content, chat_time, embedding)
            SELECT 'rule-' || id, ARRAY[id], space_id, 'decision', topic_name, now(), embedding
            FROM topics WHERE space_id = ANY(%s)
        """,
            (spaces, spaces, spaces),
        )
    for query in ("inventory hold", "retain goods"):
        response = search(client, query, space_ids=spaces, memory_limit_number=9)
        assert response.status_code == 200
        assert "degraded" not in response.json()
        project = response.json()["data"]["project_mem"]
        assert len(project["topics"]) == 9
        assert project["topics"][0]["id"] == "shop-0-1"
        assert "rule-shop-0-1" in {row["id"] for row in project["decisions"]}


def test_turn_and_episode_vectors_can_use_spare_time_on_the_same_snapshot(service, monkeypatch):
    import asyncio

    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")

    def slower(query):
        def run(cur, *args, **kwargs):
            cur.execute("SELECT pg_sleep(0.060)")
            return query(cur, *args, **kwargs)

        return run

    db = service.store.db
    scope = Scope("tenant", ("A",))
    expected = asyncio.run(service.search(scope, "release", None, ["project"], 5))
    assert "degraded" not in expected
    for name in ("search_turns_by_embedding", "search_episodes_by_embedding"):
        monkeypatch.setattr(db, name, slower(getattr(db, name)))
    assert asyncio.run(service.search(scope, "release", None, ["project"], 5)) == expected


def test_entry_lanes_share_details_and_decision_children(service, monkeypatch):
    from memos.project_dbs import postgres_rows

    store = service.store
    with sql(store) as cur:
        cur.execute("UPDATE project_entries SET embedding='[1,0,0]'")
    search = Mock(wraps=postgres_rows.execute_search)
    lookup = Mock(wraps=postgres_rows.execute_lookup)
    monkeypatch.setattr(postgres_rows, "execute_search", search)
    monkeypatch.setattr(postgres_rows, "execute_lookup", lookup)
    hits, partial = store.recall(Scope("tenant", ("A",)), "release", VECTOR, None, 5, 0)
    assert not partial
    entries = {hit.data["id"]: hit for root in hits for hit in root.entries}
    assert set(entries) == {"decision-1", "exp-1", "event-1"}
    assert len(entries["decision-1"].decision.history) == 1
    details = [c.args[3][0] for c in search.call_args_list if c.args[1] == "entry_details"]
    assert len(details) == 1
    assert sorted(details[0]) == sorted(entries)
    for name in ("decision_children", "history_conflicts"):
        assert sum(c.args[3] == name for c in lookup.call_args_list) == 1


def test_build_search_entries_after_returning_connection(service, monkeypatch):
    from memos.project_memory import store as module

    store = service.store
    transaction = store.db.transaction
    active = set()
    render = module._search_entry

    @contextmanager
    def track(*args, **kwargs):
        with transaction(*args, **kwargs) as cur:
            active.add(cur)
            yield cur
        active.remove(cur)

    def checked(*args):
        assert not active
        return render(*args)

    monkeypatch.setattr(store.db, "transaction", track)
    monkeypatch.setattr(module, "_search_entry", checked)
    hits, partial = store.recall(Scope("tenant", ("A",)), "release", VECTOR, None, 5, 0)
    assert not partial and hits[0].entries


def test_entry_similarity_excludes_noncompeting_pairs(service, monkeypatch):
    from memos.project_memory import store as module

    store = service.store
    with sql(store) as cur:
        cur.execute("UPDATE project_entries SET embedding='[1,0,0]'")
    a, b, c = "decision-1", "event-1", "exp-1"
    groups = [([(1.0, 0, {"id": key}) for key in ids], 1) for ids in ((a, b), (b, c), (a, b))]
    choose = Mock(side_effect=lambda rows, limit, scores: rows)
    monkeypatch.setattr(module, "_diverse_entries", choose)
    with store.db.transaction() as cur:
        store._diversify(cur, groups, ["A"])
    assert choose.call_count == len(groups)
    assert set(choose.call_args.args[2]) == {tuple(sorted((a, b))), tuple(sorted((b, c)))}


def test_serial_episode_reads_combine_savepoint_commands(service, monkeypatch):
    from memos.project_dbs import postgres

    execute = Mock(wraps=postgres.execute_search)
    monkeypatch.setattr(postgres, "execute_search", execute)
    episodes = service.store.search_episodes(Scope("tenant", ("A",)), "release", VECTOR, 5, 0)
    assert episodes
    controls = [c.args[1] for c in execute.call_args_list if c.args[1] in {"savepoint", "release"}]
    assert controls == ["savepoint", "savepoint"]


def test_invalid_vector_only_entry_does_not_drop_fulltext_decisions(service):
    store = service.store
    with sql(store) as cur:
        # An invalid Experience only in the vector branch must not invalidate text matches.
        cur.execute(
            "UPDATE project_entries SET embedding='[1,0,0]', extra='{}' WHERE entry_type='experience'"
        )
    hits, partial = store.recall(Scope("tenant", ("A",)), "release", VECTOR, None, 5, 0)
    assert partial
    assert {hit.data["id"] for root in hits for hit in root.entries} == {"decision-1", "event-1"}


def test_stalled_sibling_leaves_time_to_load_completed_text_matches(service, monkeypatch):
    from concurrent.futures import Future

    from memos.project_memory import store as module

    clock = time.monotonic()

    class Stalled(Future):
        def result(self, timeout=None):
            nonlocal clock
            clock += timeout
            raise TimeoutError

    store = service.store
    monkeypatch.setattr(module, "monotonic", lambda: clock)
    monkeypatch.setattr(store, "_start_vectors", lambda *_: Stalled())
    hits, partial = store.recall(Scope("tenant", ("A",)), "release", VECTOR, None, 5, 0)
    assert partial
    assert {hit.data["id"] for root in hits for hit in root.entries} == {"decision-1", "event-1"}
