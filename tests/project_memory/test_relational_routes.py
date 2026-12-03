"""HTTP Space management, memory deletion and project routing on PostgreSQL."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from memos.api.handlers.project_view import ProjectHTTPError
from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_view import RelationalProjectView
from memos.project_memory.errors import REASONS, reason_of
from memos.project_memory.plugin import CommunityProjectMemoryPlugin
from memos.project_memory.routes import create_router
from memos.project_memory.service import ProjectMemoryService
from tests.project_memory import test_add_store
from tests.project_memory.helpers import reset_project_hooks


add_store = test_add_store.add_store


@pytest.fixture
def http(add_store, project_db):
    service = ProjectMemoryService(RelationalProjectView(add_store), project_db)
    reset_project_hooks()
    plugin = CommunityProjectMemoryPlugin()
    plugin.on_load()  # registers the plugin's hooks: accept, delete, task status
    plugin._service = service
    acceptance = AddAcceptance(add_store, db=project_db)
    plugin._runtime = SimpleNamespace(
        accept=lambda request: {"task_id": acceptance.accept(request).task_id},
        status=acceptance.status,
    )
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

    app.include_router(create_router(plugin))
    app.include_router(server_router.router)
    with TestClient(app) as client:
        yield SimpleNamespace(client=client, store=add_store)
    reset_project_hooks()


def post(http, path, **body):
    return http.client.post("/product/" + path, json=body)


def create(http, name="Memmy", **extra):
    response = post(
        http,
        "create_space",
        project_id="project-a",
        space_name=name,
        **extra,
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


def add_topic(http, topic_id, space_id):
    with http.store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO topics (id, space_id, topic_name, topic_summary,
                                   topic_description, first_chat_time, last_chat_time)
               VALUES (%s, %s, 'T', '', '', now(), now())""",
            (topic_id, space_id),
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
    assert space["domains"] == []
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


@pytest.mark.parametrize("field", ["project_id", "space_name"])
def test_create_space_rejects_invalid_input(http, field):
    body = {"project_id": "p", "space_name": "A", field: " "}
    response = post(http, "create_space", **body)
    assert response.status_code == 400 and response.json()["reason"] == "FIELD_EMPTY"
    with http.store.transaction(readonly=True) as cursor:
        cursor.execute("SELECT count(*) AS n FROM spaces")
        assert cursor.fetchone()["n"] == 0


@pytest.mark.parametrize(
    ("path", "body", "status", "expected"),
    [
        ("get_space", {}, 404, "Space 不存在：nope"),
        ("update_space", {"space_name": "x"}, 200, None),
        ("delete_space", {}, 200, None),
    ],
)
def test_missing_space(http, path, body, status, expected):
    response = post(http, path, space_id="nope", **body)
    assert response.status_code == status, response.text
    if status == 200:
        assert response.json()["data"] == expected
    else:
        assert response.json()["message"] == expected
    assert post(http, "get_space", space_id="nope").status_code == 404


def test_invalid_update_input_is_reported_without_checking_the_space(http):
    response = post(http, "update_space", space_id="nope", space_name=" ")
    assert response.status_code == 400, response.text
    assert response.json()["message"] == "space_name 不能为空"


@pytest.mark.parametrize(
    "path", ["create_domains", "update_domains", "delete_domains", "list_domains"]
)
def test_domain_routes_are_retired(http, path):
    assert post(http, path, space_id="nope").status_code == 404


def test_delete_memory_by_topic_ids_and_by_space(http):
    first = create(http, "A")["space_id"]
    second = create(http, "B")["space_id"]
    for topic_id, sid in (("topic_a", first), ("topic_keep", first), ("topic_b", second)):
        add_topic(http, topic_id, sid)

    response = post(http, "delete_memory", memory_ids=["topic_b", "topic_a", "topic_gone"])
    assert response.status_code == 200
    assert response.json()["data"] is None
    assert topic_ids(http) == ["topic_keep"]

    cleared = post(http, "delete_memory", space_id=first)
    assert cleared.status_code == 200
    assert cleared.json()["data"] is None
    assert topic_ids(http) == []
    assert post(http, "get_space", space_id=first).status_code == 200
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


# ── add / search routing of the project view ────────────────────────────────


def add(http, space_ids, **extra):
    return post(
        http,
        "add",
        user_id="member",
        session_id="chat",
        allow_memory_view=["project"],
        messages=[{"role": "user", "content": "Project notes"}],
        **({"space_ids": space_ids} if space_ids is not None else {}),
        **extra,
    )


def test_add_errors_carry_reason(http):
    missing = add(http, "no-such-space")
    assert missing.status_code == 404 and missing.json()["reason"] == "SPACE_NOT_FOUND"
    response = add(http, None)
    assert response.status_code == 422 and response.json()["reason"] == "SCOPE_REQUIRED"
    # Domains play no part in Add: a Space without domains, or a domain it lacks, is fine.
    empty = create(http, "Empty")["space_id"]
    assert add(http, empty).status_code == 200
    space_id = create(http)["space_id"]
    assert add(http, space_id, domains="没有这个领域").status_code == 200
    assert add(http, space_id).status_code == 200


def test_scheduler_status_reports_project_tasks(http, monkeypatch):
    """A project task answers from the plugin; a core status of the same task is merged in."""
    import memos.api.routers.server_router as server_router

    core = {}
    monkeypatch.setattr(
        server_router.handlers.scheduler_handler,
        "handle_scheduler_status",
        lambda **kw: core.get((kw["task_id"], kw["user_id"]))
        or {"code": 200, "message": "core", "data": []},
    )

    def status(task_id, user_id="member"):
        response = http.client.get(
            "/product/scheduler/status", params={"user_id": user_id, "task_id": task_id}
        )
        assert response.status_code == 200, response.text
        return response.json()

    space_id = create(http)["space_id"]
    task_id = add(http, space_id, task_id="task-1").json()["data"][0]["task_id"]
    (task,) = status(task_id)["data"]
    assert task["task_id"] == task_id and task["status"] == "completed"
    project = task["memory_views"]["project"]
    assert project["memory_ids"] == [] and project["open_episode_messages"] == 1

    # The same add also wrote personal memory that is still running: the merged task runs.
    core[task_id, "member"] = SimpleNamespace(
        data=[{"status": "in_progress", "memory_views": {"added": 2, "updated": 1, "deleted": 0}}]
    )
    (merged,) = status(task_id)["data"]
    assert merged["status"] == "in_progress"
    assert {k: merged["memory_views"][k] for k in ("added", "updated", "deleted")} == {
        "added": 2,
        "updated": 1,
        "deleted": 0,
    }
    assert merged["memory_views"]["project"] == project

    # Another user's task id, or an unknown one, is the core's.
    assert status(task_id, user_id="other")["message"] == "core"
    assert status("missing")["message"] == "core"


def test_project_scope_is_checked_on_add_and_search(http):
    """With the project view, user_id and space_ids are required, at most 20, none blank: 422."""
    space_id = create(http)["space_id"]
    for space_ids in (None, [f"s{i}" for i in range(21)], [space_id, " "]):
        assert add(http, space_ids).status_code == 422, space_ids
        body = {"user_id": "member", "query": "x", "include_memory_view": ["project"]}
        if space_ids is not None:
            body["space_ids"] = space_ids
        assert post(http, "search", **body).status_code == 422, space_ids


def test_search_rejects_other_project_views(http):
    space_id = create(http)["space_id"]
    response = post(
        http,
        "search",
        user_id="member",
        query="q",
        space_ids=space_id,
        include_memory_view=["trajectory"],
    )
    assert response.status_code == 400


def test_project_view_disabled_returns_400(http):
    space_id = create(http)["space_id"]
    reset_project_hooks()
    response = add(http, space_id)
    assert response.status_code == 400 and "not enabled" in response.text
    assert response.json()["reason"] == "PROJECT_MEMORY_DISABLED"


def test_expected_4xx_are_not_logged_as_hook_failures(http, monkeypatch):
    """A missing space or a missing field is an expected 4xx, not a hook failure with a trace."""
    import memos.plugins.hooks as hooks_mod

    logged: list[str] = []
    monkeypatch.setattr(hooks_mod.logger, "exception", lambda msg, *a, **k: logged.append(msg % a))
    assert add(http, "no-such-space").status_code == 404
    search = {"user_id": "member", "query": "x", "include_memory_view": ["project"]}
    assert post(http, "search", **search).status_code == 422
    assert post(http, "get_space", space_id="no-such-space").status_code == 404
    assert logged == []


def test_delete_memory_routes_by_space_id_or_topic_ids(http, monkeypatch):
    import memos.api.routers.server_router as server_router

    personal, project = [], []
    monkeypatch.setattr(
        server_router.handlers.memory_handler,
        "handle_delete_memories",
        lambda delete_mem_req, naive_mem_cube: personal.append(delete_mem_req.memory_ids)
        or {"code": 200, "message": "ok", "data": {}},
    )
    monkeypatch.setattr(
        server_router.project_view,
        "delete_topics",
        lambda request: project.append((request.space_id, request.memory_ids)) or {},
    )

    # memory_ids alone that are all Topic IDs: project memory
    assert post(http, "delete_memory", memory_ids=["topic_a", "topic_b"]).status_code == 200
    # space_id alone: clear the space
    assert post(http, "delete_memory", space_id="s1").status_code == 200
    assert project == [(None, ["topic_a", "topic_b"]), ("s1", None)]
    assert personal == []

    # space_id is one delete mode: it cannot come with memory_ids or a personal delete condition
    for other in (
        {"memory_ids": ["topic_a"]},
        {"file_ids": ["file-1"]},
        {"filter": {"user_id": "u1"}},
        {"user_id": "u1"},
        {"session_id": "conv-1"},
        {"conversation_id": "conv-1"},
    ):
        response = post(http, "delete_memory", space_id="s1", **other)
        assert response.status_code == 400 and response.json()["reason"] == "INVALID_PARAM", other
    assert len(project) == 2

    # Everything else is the existing personal memory delete
    for ids in (["mem-1", "topic_a"], ["mem-1", "Topic_a", " topic_b"]):
        assert post(http, "delete_memory", memory_ids=ids).status_code == 200
    assert personal == [["mem-1", "topic_a"], ["mem-1", "Topic_a", " topic_b"]]
    assert len(project) == 2


def test_every_service_message_has_a_reason():
    messages = [
        "Space 不存在：x",
        "领域未登记：['a']",
        "同一批里领域重名：['a']",
        "同一批里 domain_id 重复：['d1']",
        "domain_id 不能为空",
        "每个 Space 最多 20 个领域",
        "领域改名冲突：a → b",
        "领域仍被主题引用，不能删除：['a']",
        "project_id 不能为空",
        "space_name 不能为空",
        "领域名称不能为空",
        "user_id and space_ids are required when using project memory",
        "space_ids accepts at most 20 spaces",
        "space_ids must not contain null or empty values",
        "domains must not contain null or empty values",
    ]
    assert [m for m in messages if not reason_of(m)] == []
    assert {reason_of(m) for m in messages} == {r for _, _, r in REASONS}
