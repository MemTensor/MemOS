"""HTTP retrieval against isolated schemas on PostgreSQL with pgvector and btree_gist."""

import os
import time

from contextlib import contextmanager
from datetime import datetime
from unittest.mock import Mock, patch
from uuid import uuid4

import pytest

from fastapi import FastAPI
from fastapi.testclient import TestClient

from memos.api.product_models import GetMemoryResponse, ProjectSearchResponse, SearchResponse
from memos.project_memory.index import Vector
from memos.project_memory.retrieval import ProjectRetrieval
from memos.project_memory.store import EvidenceUnavailableError, RetrievalStore, Scope
from tests.project_memory.helpers import add_store_on, project_db_on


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
    # Imported after the skip: CI installs the main dependencies only, without psycopg2.
    from psycopg2 import sql as pg_sql

    db = add_store_on({"dsn": dsn, "schema_name": "read_" + uuid4().hex, "embedding_dimension": 3})
    project_db = project_db_on(dsn, db.schema_name)
    store = RetrievalStore(project_db)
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
            '[{"user_id":["author"],"conversation_id":"builder","internal":true}]','{builder}',now(),now(),
            now(),now());
          UPDATE topics SET first_chat_time='2020-01-01T01:00:00Z', last_chat_time='2020-01-02T01:00:00Z',
                            extra='{"rank_time":"2030-01-01T00:00:00Z"}';
          UPDATE topics SET embedding='[0,1,0]';
          INSERT INTO project_entries(id,topic_id,space_id,entry_type,content,chat_time,extra)
          VALUES ('decision-1','topic_db','A','decision','release now',now(),'{}'),
                 ('exp-1','topic_db','A','experience','test｜build｜cache',now(),
                   '{"card":{"task_intent":"test","problem":"build","principle":"cache"},"exp_status":"verified","confidence":0.8}'),
                 ('event-1','topic_db','A','timeline','release complete',now(),'{}');
          INSERT INTO project_entries(id,topic_id,space_id,entry_type,status,parent_decision_id,content,chat_time)
          VALUES ('old','topic_db','A','decision',1,'decision-1','release later',now());
          UPDATE project_entries SET version=4 WHERE id='exp-1';
          INSERT INTO messages(project_id,conversation_key,message_id,message_seq,role,content,chat_time,accept_time,task_id)
          VALUES ('tenant','builder','u',1,'user','release plan',now(),now(),'job'),
                 ('tenant','builder','t',2,'tool','verbose output ERR409',now(),now(),'job'),
                 ('tenant','builder','a',3,'assistant','done',now(),now(),'job'),
                 ('tenant','builder','x',4,'user','hidden release',now(),now(),'job'),
                 ('tenant','second','u',1,'user','release release release',now(),now(),'job'),
                 ('other','builder','u',1,'user','foreign release',now(),now(),'job');
          INSERT INTO episodes(id,space_id,conversation_key,message_seq_start,message_seq_end,
                               topic_id,episode_summary,embedding,first_chat_time,last_chat_time)
          VALUES ('ep','A','builder',1,3,'topic_db','release summary','[1,0,0]',now(),now()),
                 ('ep2','A','second',1,1,'topic_db','lexical only',NULL,now(),now()),
                 ('other-ep','C','builder',1,1,NULL,'foreign summary','[1,0,0]',now(),now()),
                 ('partial','B','builder',2,4,NULL,NULL,NULL,now(),now());
          UPDATE messages SET tool_calls='[{"type":"function","id":"call","function":{"name":"build","arguments":"{}"}}]',tool_call_id='call'
            WHERE message_id='t' AND role='tool';
          INSERT INTO turns(project_id,conversation_key,turn_id,message_ids,content,embedding)
          VALUES ('tenant','builder','u','{u,t,a}','release plan — build — done','[1,0,0]');
        """)
    retrieval = ProjectRetrieval(store, lambda _: VECTOR)
    try:
        yield retrieval
    finally:
        retrieval.close()
        with sql(store) as cur:
            cur.execute(
                pg_sql.SQL("DROP SCHEMA {} CASCADE").format(pg_sql.Identifier(db.schema_name))
            )
        project_db.close()
        db.pool.closeall()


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


def test_space_date_filter_accepts_the_docker_timezone(client, monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_NAIVE_TZ", "+08:00")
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
        "message": "Memory detail accepts only its path ID",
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
    assert (
        ProjectSearchResponse.model_validate(response.json()).model_dump(exclude_unset=True)
        == response.json()
    )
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
    assert (decision["id"], decision["topic_id"], decision["content"]) == (
        "decision-1",
        "topic_db",
        "release now",
    )
    assert decision["sources"] == [
        {"conversation_id": "builder", "message_id": "a", "user_ids": []}
    ]
    assert set(decision) == {
        "id",
        "topic_id",
        "space_id",
        "content",
        "create_time",
        "user_ids",
        "sources",
        "relativity",
        "history",
    }
    assert decision["history"][0]["reason"] is None
    assert datetime.fromisoformat(decision["create_time"]) == datetime.fromisoformat(
        "2021-05-02T00:00:00+00:00"
    )
    assert datetime.fromisoformat(decision["history"][0]["create_time"]) == datetime.fromisoformat(
        "2021-05-01T00:00:00+00:00"
    )
    assert project["episodes"] == project["messages"] == []
    (experience,) = search(client, "cache", relativity=0).json()["data"]["project_mem"][
        "experiences"
    ]
    assert set(experience) == {
        "id",
        "topic_id",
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


def test_experience_source_submitters_across_queries(client, service):
    with sql(service.store) as cur:
        cur.execute("""
          UPDATE project_entries SET extra = extra || '{"sources":[
            {"conversation_id":"builder","message_id":"u","user_id":"stored","role_id":"speaker"},
            {"episode_id":"ep","message_id":"a","role_id":"another-speaker"},
            {"conversation_id":"builder","message_id":"t"},
            {"conversation_id":"second","message_id":"u","role_id":"unknown-speaker"},
            {"user_id":""}
          ]}'::jsonb WHERE id='exp-1';
          INSERT INTO add_jobs (episode_id, project_id, space_id, conversation_key, user_id,
                                task_ids, stage, accept_time, organize_result)
          VALUES ('ep','tenant','A','builder','first-caller','{job,space-job}',5,now(),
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


def test_decision_history_and_progress_keep_per_message_members(client, service):
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE project_entries SET extra =
                '{"sources":[{"conversation_id":"builder","message_id":"a","user_ids":["alice","bob"]},
                             {"conversation_id":"builder","message_id":"u","user_id":"carol"}]}'
            WHERE id IN ('decision-1','event-1');
            UPDATE project_entries SET extra =
                '{"source":{"conversation_id":"builder","message_id":"u","user_id":"carol"},
                  "change_source":{"conversation_id":"builder","message_id":"a","user_ids":["alice","bob"]}}'
            WHERE id='old';
        """)
    topic = get(client, "topic_db").json()["data"]
    ranked = search(client, "release", relativity=0).json()["data"]["project_mem"]
    for decision in (
        topic["decisions"][0],
        get(client, "decision-1").json()["data"],
        ranked["decisions"][0],
    ):
        assert "source" not in decision
        assert [s["user_ids"] for s in decision["sources"]] == [["alice", "bob"], ["carol"]]
        prior = decision["history"][0]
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
        "memory_id"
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
    assert datetime.fromisoformat(topic["create_time"]) == datetime.fromisoformat(
        "2020-01-01T01:00:00+00:00"
    )
    assert datetime.fromisoformat(topic["update_time"]) == datetime.fromisoformat(
        "2020-01-02T01:00:00+00:00"
    )
    assert not {"domain", "rank_time", "relativity"} & topic.keys()
    assert "user_labels" not in topic["decisions"][0]
    (experience,) = topic["experiences"]
    assert experience["content"] == "test｜build｜cache" and experience["version"] == 4
    assert set(experience["card"]) == {
        "task_intent",
        "problem",
        "technical_context",
        "failed_shape",
        "principle",
        "validation",
        "anchors",
    }
    item = client.get("/product/get_memory/old").json()["data"]
    assert item["id"] == "decision-1" and item["history"]
    assert item["sources"] == [] and "source" not in item
    assert not {"user_labels", "domain", "item_type"} & item.keys()
    filtered = client.post(
        "/product/get_memory",
        json={"space_id": "A", "filter": {"updated_at": {"lt": "2020-01-03T00:00:00Z"}}},
    ).json()["data"]
    assert filtered["total"] == 1
    with sql(service.store) as cur:
        cur.execute("""INSERT INTO topics(id,space_id,topic_name,topic_summary,topic_description,create_time,update_time)
          SELECT 'page-'||n,'A','topic','','',now(),now() FROM generate_series(1,51) n""")
    all_topics = client.post("/product/get_memory", json={"space_id": "A"}).json()["data"]
    assert set(all_topics) == {"topic_detail_list", "total"}
    assert len(all_topics["topic_detail_list"]) == 10 and all_topics["total"] == 52
    for params in ({"size": 51}, {"page_size": 51}):
        assert (
            client.post("/product/get_memory", json={"space_id": "A", **params}).status_code == 422
        )
    mixed = client.post("/product/get_memory", json={"space_id": "A", "user_id": "u"})
    assert mixed.status_code == 400


@pytest.fixture
def published_windows(service):
    """Simulate the legacy published-window layout for compatibility reads."""
    with sql(service.store) as cur:
        cur.execute("""
          CREATE TABLE domains (id text PRIMARY KEY, space_id text NOT NULL, domain text NOT NULL);
          INSERT INTO domains(id,space_id,domain) VALUES ('dev','A','开发'),('ops','A','运维'),('b','B','开发');
          ALTER TABLE messages ADD COLUMN turn_id text, ADD COLUMN chunk_map jsonb DEFAULT '{}';
          DROP TABLE add_jobs;
          CREATE TABLE add_jobs (
             job_kind text, project_id text, conversation_key text, accept_time timestamptz,
             scope_ranges jsonb, index_progress jsonb, window_key text, window_data jsonb, embedding vector(3)
          );
          INSERT INTO add_jobs(job_kind,project_id,conversation_key,accept_time,scope_ranges,index_progress)
          VALUES ('accept','tenant','builder',now(),
             '[{"space_id":"A","domain_id":"dev","first_seq":1,"last_seq":2},
               {"space_id":"A","domain_id":"ops","first_seq":3,"last_seq":3},
               {"space_id":"B","domain_id":"b","first_seq":2,"last_seq":4}]',
             '{"window_keys":["all","first-two","other-model","no-vector"]}');
          UPDATE messages SET turn_id='u' WHERE conversation_key='builder';
          UPDATE messages SET chunk_map='{"/content":[
              {"chunk_index":0,"start_offset":0,"end_offset":18,"content":"verbose output ERR"},
              {"chunk_index":1,"start_offset":16,"end_offset":21,"content":"RR409"}
          ]}' WHERE message_id='t';
          UPDATE messages SET tool_calls='[{"id":"call","function":{"name":"build","arguments":"𠮷路径-ERR409"}}]'
            WHERE message_id='t';
          INSERT INTO add_jobs(job_kind,project_id,conversation_key,window_key,window_data,embedding)
          SELECT 'window','tenant','builder',key,
            jsonb_build_object('content',key,'model_id',model_id,'source_refs',refs::jsonb,
                               'first_seq',1,'last_seq',3),vec::vector
          FROM (VALUES
             ('all','fixture','[{"message_id":"u","source_path":"/content","start":0,"end":3},
                                {"message_id":"a","source_path":"/content","start":0,"end":4}]','[1,0,0]'),
             ('first-two','fixture','[{"message_id":"u","source_path":"/content","start":0,"end":3},
                     {"message_id":"t","source_path":"/tool_calls/0/function/arguments","start":0,"end":3}]','[1,0,0]'),
             ('other-model','other','[{"message_id":"t","source_path":"/content","start":0,"end":3}]','[1,0,0]'),
             ('unlinked','fixture','[{"message_id":"t","source_path":"/content","start":0,"end":3}]','[1,0,0]'),
             ('no-vector','fixture','[{"message_id":"t","source_path":"/content","start":0,"end":3}]',NULL)
          ) rows(key,model_id,refs,vec);
        """)
    return service


def test_published_windows_require_all_sources_in_one_authorized_space_and_domain(
    client, published_windows
):
    data = search(client, space_ids=["A", "B"]).json()["data"]["project_mem"]
    hits = {row["message_id"]: row for row in data["messages"]}
    assert hits == {
        "u": {"message_id": "u", "conversation_id": "builder", "content": "rel", "relativity": 1},
        "t": {
            "message_id": "t",
            "conversation_id": "builder",
            "content": "𠮷路径",
            "relativity": 1,
        },
    }
    assert not search(client, space_ids="B").json()["data"]["project_mem"]["messages"]
    scope = Scope("tenant", ("A",))
    detail = published_windows.store.get(scope, "first-two", "window", "builder")
    assert {ref["message_id"] for ref in detail["source_refs"]} == hits.keys()
    with sql(published_windows.store) as cur:
        cur.execute("UPDATE spaces SET clear_time=clock_timestamp() WHERE id='A'")
    assert published_windows.store.get(scope, "first-two", "window", "builder") is None


def test_grep_and_read_source_authorization_pagination_and_unicode(published_windows):
    store = published_windows.store
    scope = Scope("tenant", ("A",), domain_ids=frozenset({"dev"}))
    with sql(store) as cur:
        cur.execute("UPDATE messages SET content=repeat('ERR409 ', 20) WHERE message_id='u'")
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
    assert store.read_message(scope, "builder", "a", "/content") is None
    assert store.read_message(Scope("other", ("C",)), "builder", "t", "/content") is None


@pytest.mark.parametrize("embedding", [None, lambda _: Vector(model="fixture", values=[1, 0])])
def test_lexical_survives_unavailable_or_wrong_dimension_embedding(client, service, embedding):
    service.embed = embedding
    data = search(client).json()["data"]["project_mem"]
    assert data["topics"]
    assert not data["messages"]


@pytest.mark.parametrize("embedding", [None, lambda _: Vector(model="fixture", values=[1, 0])])
def test_search_reads_open_episode_chunks_without_working_embeddings(client, service, embedding):
    service.embed = embedding
    with sql(service.store) as cur:
        cur.execute("""
            UPDATE messages SET content='前缀𠮷 release plan'
            WHERE project_id='tenant' AND conversation_key='builder' AND message_id='u';
            UPDATE messages SET attachments='[{"part_index":0,"type":"file","status":"done",
                "text":"Archive lanternstamp"}]'
            WHERE project_id='tenant' AND conversation_key='builder' AND message_id='t';
            INSERT INTO add_jobs
                (episode_id,project_id,space_id,conversation_key,user_id,task_ids,accept_time)
            VALUES ('ep','tenant','A','builder','author',ARRAY['job'],now());
            INSERT INTO message_chunks
                (id,project_id,conversation_key,chunk_seq,chunk_kind,message_seq_start,
                 message_seq_end,source_refs,content,token_count,embedding,embed_status)
            VALUES ('source-release','tenant','builder',1,'dialog',1,2,
                '[{"message_id":"u","source_path":"/content","start":2,"end":16},
                  {"message_id":"t","source_path":"/content","start":0,"end":21}]',
                E'𠮷 release plan\nverbose output ERR409',7,'[1,0,0]','done'),
                ('source-attachment','tenant','builder',2,'attachment',2,2,
                '[{"message_id":"t","source_path":"/attachments/0/text","start":8,"end":20}]',
                'lanternstamp',1,NULL,'skipped');
        """)

    response = search(client, space_ids=["A", "B"])
    assert response.status_code == 200
    messages = response.json()["data"]["project_mem"]["messages"]
    assert {hit["message_id"]: hit["content"] for hit in messages} == {
        "u": "𠮷 release plan",
        "t": "verbose output ERR409",
    }
    for query, content in (("ERR409", "verbose output ERR409"), ("lanternstamp", "lanternstamp")):
        response = search(client, query=query, memory_limit_number=1)
        assert response.status_code == 200
        [hit] = response.json()["data"]["project_mem"]["messages"]
        assert (hit["message_id"], hit["content"]) == ("t", content)
    for excluded in ("B", "C"):
        response = search(client, space_ids=excluded)
        assert response.status_code == 200
        assert response.json()["data"]["project_mem"]["messages"] == []


def test_tenant_clear_and_partial_scope(client, service):
    assert search(client, space_ids=["A", "C"]).status_code == 200
    assert search(client, space_ids=["A", "missing"]).status_code == 404
    with sql(service.store) as cur:
        cur.execute("UPDATE spaces SET clear_time=clock_timestamp() WHERE id='A'")
        cur.execute("DELETE FROM topics WHERE space_id='A'")
    data = search(client).json()["data"]
    assert all(not hits for hits in data["project_mem"].values())
    assert get(client, "topic_db").json()["data"] == {}


def test_read_and_list_contract(client):
    project = search(client).json()["data"]["project_mem"]
    (topic,) = project["topics"]
    (decision,) = project["decisions"]
    assert (decision["id"], topic["id"]) == ("decision-1", "topic_db")
    assert decision["topic_id"] == topic["id"]
    (timeline,) = project["timelines"]
    assert set(timeline) == {
        "id",
        "topic_id",
        "space_id",
        "content",
        "create_time",
        "user_ids",
        "sources",
        "relativity",
    }
    assert decision["history"][0]["reason"] is None
    detail = get(client, "topic_db").json()["data"]
    assert detail["experiences"][0]["card"]["principle"] == "cache"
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


def test_conversation_reads_require_published_source_grants(client, service):
    removed = client.post(
        "/product/get_message", json={"conversation_id": "builder", "space_id": "A"}
    )
    assert removed.status_code == 404
    scope = Scope("tenant", ("A",))
    with pytest.raises(EvidenceUnavailableError):
        service.store.read_message(scope, "builder", "u", "/content")
    with pytest.raises(EvidenceUnavailableError):
        service.store.grep_messages(scope, "release")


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
        assert data["project_mem"]["messages"] == []
        assert data["project_mem"]["topics"][0]["id"] == "topic_db"
    p95 = sorted(samples[1:])[47]
    print(f"Project HTTP search (10,000 topics): p95 {p95:.1f} ms")
    assert p95 <= 500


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
                          conversation_ids,create_time,update_time)
                       SELECT 't-'||n,'A','repair','', '',
                              CASE WHEN n=29 THEN '{builder}'::text[] ELSE '{}'::text[] END,
                              now(), now() FROM generate_series(1,29) n""")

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
        cur.execute("""INSERT INTO project_entries(id,topic_id,space_id,entry_type,content,chat_time,update_time,extra)
                       SELECT kind||n, 'topic_db', 'A', kind, 'entry '||n, now()+n*interval '1 day',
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
        "topic_id": "topic_db",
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
