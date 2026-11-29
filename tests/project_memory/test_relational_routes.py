"""Space, Domain and delete/memory over HTTP on the relational store.

These pin the behaviour of the interfaces served by project_dbs. Storage does not check that
a space exists: get_space reads it (404) and create_domains learns it from the insert (404);
the other writes do nothing on a missing space, and update/delete_space answer data null.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from memos.api.handlers.project_view import ProjectHTTPError
from memos.plugins.hook_defs import H
from memos.plugins.hooks import register_hook
from memos.project_memory.add_view import RelationalProjectView
from memos.project_memory.judge import ModelHub
from memos.project_memory.plugin import _tagged
from memos.project_memory.routes import create_router
from memos.project_memory.service import ProjectMemoryService
from tests.project_memory import test_add_store
from tests.project_memory.helpers import reset_project_hooks


add_store = test_add_store.add_store


@pytest.fixture
def http(add_store, project_db):
    service = ProjectMemoryService(
        RelationalProjectView(add_store), ModelHub(llm=None), project_db=project_db
    )
    reset_project_hooks()
    register_hook(H.PROJECT_MEMORY_ACCEPT, lambda **kw: None)  # marks the plugin as enabled
    register_hook(H.PROJECT_MEMORY_DELETE, _tagged(lambda request, **kw: service.delete(request)))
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

    @app.exception_handler(ProjectHTTPError)
    async def project_error(_request, exc: ProjectHTTPError):
        body = {"code": exc.status_code, "message": str(exc.detail), "data": None}
        if exc.reason:
            body["reason"] = exc.reason
        return JSONResponse(status_code=exc.status_code, content=body)

    app.include_router(create_router(SimpleNamespace(service=service)))
    app.include_router(server_router.router)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, store=add_store)
    reset_project_hooks()


def post(http, path, **body):
    return http.client.post("/product/" + path, json=body)


def create(http, name="Memmy", domains=("开发", "运维"), **extra):
    response = post(
        http,
        "create_space",
        project_id="project-a",
        space_name=name,
        domains=[{"name": d, "description": f"{d}说明"} for d in domains],
        **extra,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def add_topic(http, topic_id, space_id, domain_name):
    with http.store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO topics (id, space_id, domain_id, topic_name, topic_summary,
                                   topic_description, first_chat_time, last_chat_time)
               SELECT %s, %s, id, 'T', '', '', now(), now() FROM domains
               WHERE space_id = %s AND domain = %s""",
            (topic_id, space_id, space_id, domain_name),
        )
        cursor.execute(
            """INSERT INTO project_entries (id, topic_id, space_id, entry_type, content,
                                           chat_time, user_ids)
               VALUES (%s, %s, %s, 'decision', 'D', now(), '{member}')""",
            ("decision_of_" + topic_id, topic_id, space_id),
        )


def topic_ids(http):
    with http.store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT id FROM topics ORDER BY id")
        return [row["id"] for row in cursor.fetchall()]


def test_space_create_get_update_delete(http):
    space = create(http, instructions="先写测试")
    assert space["space_name"] == "Memmy" and space["instructions"] == "先写测试"
    assert [(d["name"], d["description"]) for d in space["domains"]] == [
        ("开发", "开发说明"),
        ("运维", "运维说明"),
    ]
    assert all(d["domain_id"] for d in space["domains"])
    assert set(space) == {
        "space_id",
        "space_name",
        "instructions",
        "domains",
        "create_time",
        "update_time",
    }
    sid = space["space_id"]

    got = post(http, "get_space", space_id=sid).json()["data"]
    assert {k: got[k] for k in ("space_id", "space_name", "instructions")} == {
        "space_id": sid,
        "space_name": "Memmy",
        "instructions": "先写测试",
    }
    assert got["domains"] == space["domains"]

    response = post(http, "update_space", space_id=sid, space_name=" MemOS ")
    assert response.status_code == 200 and response.json()["data"] is None
    updated = post(http, "get_space", space_id=sid).json()["data"]
    assert (updated["space_name"], updated["instructions"]) == ("MemOS", "先写测试")
    assert post(http, "update_space", space_id=sid, instructions="").json()["data"] is None
    updated = post(http, "get_space", space_id=sid).json()["data"]
    assert (updated["space_name"], updated["instructions"]) == ("MemOS", "")
    assert updated["update_time"] >= got["update_time"]

    deleted = post(http, "delete_space", space_id=sid)
    assert deleted.status_code == 200 and deleted.json()["data"] is None
    assert deleted.json()["message"] == "Space deleted"
    missing = post(http, "get_space", space_id=sid)
    assert missing.status_code == 404 and missing.json()["reason"] == "SPACE_NOT_FOUND"


def test_create_space_lists_domains_in_request_order(http):
    space = create(http, domains=("运维", "开发", "测试"))
    assert [d["name"] for d in space["domains"]] == ["运维", "开发", "测试"]


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ({"project_id": " ", "space_name": "A"}, "FIELD_EMPTY"),
        ({"project_id": "p", "space_name": " "}, "FIELD_EMPTY"),
        ({"project_id": "p", "space_name": "A", "domains": [{"name": " "}]}, "FIELD_EMPTY"),
        (
            {"project_id": "p", "space_name": "A", "domains": [{"name": "甲"}, {"name": "甲"}]},
            "DOMAIN_DUPLICATE",
        ),
        (
            {
                "project_id": "p",
                "space_name": "A",
                "domains": [{"name": f"d{i}"} for i in range(21)],
            },
            "DOMAIN_LIMIT_EXCEEDED",
        ),
    ],
)
def test_create_space_rejects_invalid_input(http, body, reason):
    response = post(http, "create_space", **body)
    assert response.status_code == 400 and response.json()["reason"] == reason
    with http.store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT count(*) AS n FROM spaces")
        assert cursor.fetchone()["n"] == 0


@pytest.mark.parametrize(
    ("path", "body", "status", "expected"),
    [
        ("get_space", {}, 404, "Space 不存在：nope"),
        ("create_domains", {"domains": [{"name": "x"}]}, 404, "Space 不存在：nope"),
        ("update_space", {"space_name": "x"}, 200, None),
        ("delete_space", {}, 200, None),
        (
            "update_domains",
            {"domains": [{"domain_id": "d", "new_name": "x"}]},
            400,
            "领域未登记：d",
        ),
        ("delete_domains", {"domain_ids": ["d"]}, 200, None),
        ("list_domains", {}, 200, {"domains": []}),
    ],
)
def test_missing_space(http, path, body, status, expected):
    response = post(http, path, space_id="nope", **body)
    assert response.status_code == status, response.text
    if status == 200:
        assert response.json()["data"] == expected
    else:
        assert response.json()["message"] == expected
    assert post(http, "get_space", space_id="nope").status_code == 404  # nothing was created


@pytest.mark.parametrize(
    ("path", "body", "message"),
    [
        ("update_space", {"space_name": " "}, "space_name 不能为空"),
        ("create_domains", {"domains": [{"name": " "}]}, "领域名称不能为空"),
        (
            "create_domains",
            {"domains": [{"name": "甲"}, {"name": "甲"}]},
            "同一批里领域重名：['甲']",
        ),
        ("update_domains", {"domains": [{"domain_id": " "}]}, "domain_id 不能为空"),
        (
            "update_domains",
            {"domains": [{"domain_id": "d"}, {"domain_id": "d"}]},
            "同一批里 domain_id 重复：['d']",
        ),
        ("delete_domains", {"domain_ids": ["d", "d"]}, "同一批里 domain_id 重复：['d']"),
    ],
)
def test_invalid_input_is_reported_without_checking_the_space(http, path, body, message):
    response = post(http, path, space_id="nope", **body)
    assert response.status_code == 400, response.text
    assert response.json()["message"] == message


def test_domain_create_update_delete_list(http):
    space = create(http)
    sid = space["space_id"]
    ids = {d["name"]: d["domain_id"] for d in space["domains"]}

    # An existing name is skipped and keeps its description; only new domains come back,
    # in request order.
    created = post(
        http,
        "create_domains",
        space_id=sid,
        domains=[{"name": "测试"}, {"name": "开发", "description": "改不了"}, {"name": "文档"}],
    ).json()["data"]["domains"]
    assert [(d["name"], d["description"]) for d in created] == [("测试", ""), ("文档", "")]
    ids["测试"] = created[0]["domain_id"]
    ids["文档"] = created[1]["domain_id"]

    # Rename keeps the ID; description alone leaves the name; empty string clears it.
    assert (
        post(
            http,
            "update_domains",
            space_id=sid,
            domains=[
                {"domain_id": ids["开发"], "new_name": "研发"},
                {"domain_id": ids["运维"], "description": ""},
            ],
        ).json()["data"]
        is None
    )
    listed = post(http, "list_domains", space_id=sid).json()["data"]["domains"]
    assert [(d["domain_id"], d["name"], d["description"]) for d in listed] == [
        (ids["开发"], "研发", "开发说明"),
        (ids["运维"], "运维", ""),
        (ids["文档"], "文档", ""),
        (ids["测试"], "测试", ""),
    ]
    assert post(http, "get_space", space_id=sid).json()["data"]["domains"] == listed

    # Unknown IDs are ignored; deleting leaves the others in place.
    assert (
        post(http, "delete_domains", space_id=sid, domain_ids=[ids["测试"], "gone"]).json()["data"]
        is None
    )
    assert [
        d["name"] for d in post(http, "list_domains", space_id=sid).json()["data"]["domains"]
    ] == [
        "研发",
        "运维",
        "文档",
    ]


def test_domain_rename_reaches_topics(http):
    space = create(http)
    sid = space["space_id"]
    add_topic(http, "topic_a", sid, "开发")
    dev = space["domains"][0]["domain_id"]
    post(http, "update_domains", space_id=sid, domains=[{"domain_id": dev, "new_name": "研发"}])
    with http.store.transaction(readonly=True) as cursor:
        cursor.execute(
            "SELECT d.domain FROM topics t JOIN domains d ON d.id = t.domain_id WHERE t.id = %s",
            ("topic_a",),
        )
        assert cursor.fetchone()["domain"] == "研发"


@pytest.mark.parametrize(
    ("path", "items", "reason"),
    [
        ("create_domains", [{"name": "甲"}, {"name": "甲"}], "DOMAIN_DUPLICATE"),
        ("create_domains", [{"name": " "}], "FIELD_EMPTY"),
        ("create_domains", [{"name": f"d{i}"} for i in range(19)], "DOMAIN_LIMIT_EXCEEDED"),
        ("update_domains", [{"domain_id": "unknown", "new_name": "x"}], "DOMAIN_NOT_REGISTERED"),
        ("update_domains", [{"domain_id": " ", "new_name": "x"}], "FIELD_EMPTY"),
        ("update_domains", "rename_to_existing", "DOMAIN_RENAME_CONFLICT"),
        ("update_domains", "swap", "DOMAIN_RENAME_CONFLICT"),
        ("update_domains", "rename_to_blank", "DOMAIN_RENAME_CONFLICT"),
        ("update_domains", "duplicate_ids", "DOMAIN_DUPLICATE"),
        ("delete_domains", "duplicate_ids", "DOMAIN_DUPLICATE"),
        ("delete_domains", "in_use", "DOMAIN_IN_USE"),
    ],
)
def test_domain_errors_leave_the_space_unchanged(http, path, items, reason):
    space = create(http)
    sid = space["space_id"]
    dev, ops = (d["domain_id"] for d in space["domains"])
    original = items
    if items == "rename_to_existing":
        items = [{"domain_id": dev, "new_name": "运维"}]
    elif items == "swap":
        items = [{"domain_id": ops, "new_name": "开发"}, {"domain_id": dev, "new_name": "运维"}]
    elif items == "rename_to_blank":
        items = [{"domain_id": dev, "description": "x"}, {"domain_id": ops, "new_name": "  "}]
    elif items == "duplicate_ids":
        items = (
            [{"domain_id": dev, "description": "a"}, {"domain_id": dev, "description": "b"}]
            if path == "update_domains"
            else [dev, dev]
        )
    elif items == "in_use":
        add_topic(http, "topic_a", sid, "开发")
        items = [ops, dev]
    key = "domain_ids" if path == "delete_domains" else "domains"
    response = post(http, path, space_id=sid, **{key: items})
    assert response.status_code == 400 and response.json()["reason"] == reason
    message = {"swap": "领域改名冲突：运维 → 开发", "rename_to_blank": "领域改名冲突：运维 → "}
    if isinstance(original, str) and original in message:
        assert response.json()["message"] == message[original]
    assert post(http, "list_domains", space_id=sid).json()["data"]["domains"] == space["domains"]


def test_delete_memory_by_topic_ids_and_by_space(http):
    first = create(http, "A")["space_id"]
    second = create(http, "B")["space_id"]
    for topic_id, sid in (("topic_a", first), ("topic_keep", first), ("topic_b", second)):
        add_topic(http, topic_id, sid, "开发")

    response = post(http, "delete_memory", memory_ids=["topic_b", "topic_a", "topic_gone"])
    assert response.status_code == 200
    assert response.json()["data"] == {"deleted_topic_ids": ["topic_a", "topic_b"]}
    assert topic_ids(http) == ["topic_keep"]

    cleared = post(http, "delete_memory", space_id=first)
    assert cleared.status_code == 200
    assert cleared.json()["data"] == {"space_id": first, "deleted_topic_ids": ["topic_keep"]}
    assert topic_ids(http) == []
    # Clearing keeps the space and its domains.
    assert [
        d["name"] for d in post(http, "list_domains", space_id=first).json()["data"]["domains"]
    ] == [
        "开发",
        "运维",
    ]
    missing = post(http, "delete_memory", space_id="nope")
    assert missing.status_code == 404 and missing.json()["reason"] == "SPACE_NOT_FOUND"


def test_plugin_needs_project_db_on_the_relational_path():
    from memos.project_memory.plugin import CommunityProjectMemoryPlugin

    plugin = CommunityProjectMemoryPlugin()
    plugin.on_load()  # registers the plugin's hooks
    shared = {
        "redis_client": Mock(),
        "mem_scheduler": SimpleNamespace(use_redis_queue=True, disabled_handlers=()),
        "submit_scheduler_messages": Mock(),
        "project_add_store": Mock(),
    }
    try:
        with pytest.raises(RuntimeError, match="project_db"):
            plugin._build_service(shared)
    finally:
        reset_project_hooks()
