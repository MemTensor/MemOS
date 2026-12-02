"""Space, Domain, delete/memory and the project routing of add/search over HTTP on the
relational store.

These pin the behaviour of the interfaces served by project_dbs. Storage does not check that
a space exists: get_space reads it (404) and create_domains learns it from the insert (404);
the other writes do nothing on a missing space, and update/delete_space answer data null.
Add goes through the plugin's acceptance hook; its runtime is replaced by the acceptance alone.
"""

from __future__ import annotations

import uuid

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from memos.api.handlers.project_view import ProjectHTTPError
from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_store import json_value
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
    plugin.on_load()  # registers the plugin's hooks: accept, delete, task status, Add stages
    plugin._service = service
    acceptance = AddAcceptance(add_store)
    plugin._runtime = SimpleNamespace(
        accept=lambda request: {"task_id": acceptance.accept(request).task_id},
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


def open_task(
    http,
    space_id,
    *,
    project_id="project-a",
    user_id="member",
    task_id="task",
    stage=0,
    outcome="pending",
    seq=(1, 1),
    topic_ids=(),
    conversation="chat",
    error=None,
):
    """An Episode with its add_jobs row, as acceptance leaves it. Status tests seed the row:
    acceptance itself is not migrated to the reviewed add_jobs layout on this branch."""
    episode_id = f"episode_{uuid.uuid4().hex}"
    with http.store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO episodes (id, space_id, conversation_key, message_seq_start,
                   message_seq_end, first_chat_time, last_chat_time)
               VALUES (%s, %s, %s, %s, %s, now(), now())""",
            (episode_id, space_id, conversation, seq[0], seq[1]),
        )
        cursor.execute(
            """INSERT INTO add_jobs (episode_id, project_id, space_id, conversation_key,
                   user_id, task_ids, domain_ids, stage, outcome, accept_time, topic_ids,
                   organize_result, error)
               VALUES (%s, %s, %s, %s, %s, %s, '{}', %s, %s, now(), %s, %s, %s)""",
            (
                episode_id,
                project_id,
                space_id,
                conversation,
                user_id,
                [task_id],
                int(stage),
                outcome,
                list(topic_ids),
                json_value(
                    {
                        "task_ranges": {task_id: list(seq)},
                        "task_owners": {task_id: {"user_id": user_id}},
                    }
                ),
                json_value(error) if error is not None else None,
            ),
        )
    return episode_id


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
    assert response.json()["data"] is None
    assert topic_ids(http) == ["topic_keep"]

    cleared = post(http, "delete_memory", space_id=first)
    assert cleared.status_code == 200
    assert cleared.json()["data"] is None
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
        # The status hook reports a service that cannot be built as 503, not as a raw error.
        plugin.context = {"shared": shared, "configs": {}}
        with pytest.raises(ProjectHTTPError) as unready:
            plugin._task_status("task")
        assert (unready.value.status_code, unready.value.reason) == (503, "STORE_UNAVAILABLE")
        assert "project_db" not in str(unready.value.detail)
    finally:
        reset_project_hooks()


def test_plugin_hands_the_service_status_to_the_runtime(monkeypatch):
    """The runtime's sync replay reads the Task status through the service."""
    from memos.project_memory import plugin as plugin_module

    built = {}

    class Runtime:
        def __init__(self, *_args, **kwargs):
            built.update(kwargs)

        def start(self):
            pass

        def stop(self):
            pass

    monkeypatch.setattr(plugin_module, "EpisodeAddRuntime", Runtime)
    plugin = CommunityProjectMemoryPlugin()
    plugin.on_load()
    shared = {
        "redis_client": Mock(),
        "mem_scheduler": SimpleNamespace(use_redis_queue=True, disabled_handlers=()),
        "submit_scheduler_messages": Mock(),
        "project_add_store": Mock(),
        "project_db": Mock(),
    }
    try:
        service = plugin._build_service(shared)
        assert built["task_status"] == service.task_status
    finally:
        if plugin._add_queue is not None:
            plugin._add_queue.stop()
        reset_project_hooks()


# ── add / search routing of the project view ────────────────────────────────


def add(http, space_ids, **extra):
    return post(
        http,
        "add",
        user_id="member",
        conversation_id="chat",
        allow_memory_view=["project"],
        messages=[{"role": "user", "content": "Project notes"}],
        **({"space_ids": space_ids} if space_ids is not None else {}),
        **extra,
    )


def test_add_errors_carry_reason(http):
    missing = add(http, "no-such-space")
    assert missing.status_code == 404 and missing.json()["reason"] == "SPACE_NOT_FOUND"
    empty = create(http, "Empty", domains=())["space_id"]
    response = add(http, empty)
    assert response.status_code == 400
    assert response.json()["reason"] == "SPACE_DOMAIN_NOT_CONFIGURED"
    space_id = create(http)["space_id"]
    response = add(http, space_id, domains="没有这个领域")
    assert response.status_code == 400 and response.json()["reason"] == "DOMAIN_NOT_REGISTERED"
    response = add(http, None)
    assert response.status_code == 422 and response.json()["reason"] == "SCOPE_REQUIRED"
    assert add(http, space_id).status_code == 200


def test_scheduler_status_with_user_id_merges_the_personal_status(http, monkeypatch):
    """With user_id the project task is read first and the core status of the same task is
    merged into it; a task unknown to project memory is the core's."""
    from fastapi import HTTPException

    import memos.api.routers.server_router as server_router

    core = {}
    seen = []

    def handle(**kw):
        seen.append(kw)
        answer = core.get((kw["task_id"], kw["user_id"]))
        if isinstance(answer, Exception):
            raise answer
        return answer or {"code": 200, "message": "core", "data": []}

    monkeypatch.setattr(server_router.handlers.scheduler_handler, "handle_scheduler_status", handle)

    def status(task_id=None, user_id="member", **extra):
        params = {"user_id": user_id, **({"task_id": task_id} if task_id else {}), **extra}
        response = http.client.get("/product/scheduler/status", params=params)
        assert response.status_code == 200, response.text
        return response.json()

    space_id = create(http)["space_id"]
    open_task(http, space_id, task_id="task-1")
    # Personal memory has nothing for the task (core 404): the project status alone.
    core["task-1", "member"] = HTTPException(404, "not found")
    (task,) = status("task-1")["data"]
    assert task["task_id"] == "task-1" and task["status"] == "completed"
    project = task["memory_views"]["project"]
    assert project == {"memory_ids": [], "open_episode_messages": 1}
    assert seen[-1]["prefer_running"] is True

    # The same add also wrote personal memory that is still running: the merged task runs.
    core["task-1", "member"] = SimpleNamespace(
        data=[{"status": "in_progress", "memory_views": {"added": 2, "updated": 1, "deleted": 0}}]
    )
    (merged,) = status("task-1")["data"]
    assert merged["status"] == "in_progress"
    assert {k: merged["memory_views"][k] for k in ("added", "updated", "deleted")} == {
        "added": 2,
        "updated": 1,
        "deleted": 0,
    }
    assert merged["memory_views"]["project"] == project
    # The core's real items carry no memory_views: the status merges, the views stay project's.
    from memos.api.product_models import StatusResponse, StatusResponseItem

    core["task-1", "member"] = StatusResponse(
        data=[StatusResponseItem(task_id="task-1", status="failed")]
    )
    (failed,) = status("task-1")["data"]
    assert failed["status"] == "failed" and failed["memory_views"]["project"] == project
    core.clear()

    # The project part is not filtered by user: another user sees it merged with their own.
    assert status("task-1", user_id="other")["data"][0]["memory_views"]["project"] == project

    # Unknown to project memory, or another project's: the core answers alone, as before.
    assert status("missing")["message"] == "core"
    assert status("task-1", project_id="project-b")["message"] == "core"
    assert "prefer_running" not in seen[-1]
    # Without task_id: the user's personal tasks.
    assert status()["message"] == "core"
    assert seen[-1]["task_id"] is None


def test_scheduler_status_without_user_id_reads_the_project_task(http, monkeypatch):
    """No user_id: the project-memory task, found by task_id alone (no owner check, no
    metrics, nothing personal). project_id, when given, must own every Episode of the task."""
    import memos.api.routers.server_router as server_router

    def no_core(**_kw):
        raise AssertionError("the personal status must not be read")

    monkeypatch.setattr(
        server_router.handlers.scheduler_handler, "handle_scheduler_status", no_core
    )

    def status(**params):
        return http.client.get("/product/scheduler/status", params=params)

    space_id = create(http)["space_id"]
    open_task(http, space_id, task_id="pm_task-1", project_id="project-a", user_id="member")
    for params in ({}, {"project_id": "project-a"}, {"project_id": ""}, {"user_id": ""}):
        response = status(task_id="pm_task-1", **params)
        assert response.status_code == 200, (params, response.text)
        (task,) = response.json()["data"]
        assert task["task_id"] == "pm_task-1" and task["status"] == "completed"
        assert task["memory_views"] == {
            "added": 0,
            "updated": 0,
            "deleted": 0,
            "project": {"memory_ids": [], "open_episode_messages": 1},  # no metrics
        }

    # Another project or an unknown task: 404. No task_id: 422.
    assert status(task_id="pm_task-1", project_id="project-c").status_code == 404
    assert status(task_id="missing").status_code == 404
    assert status(task_id="missing", project_id="project-a").status_code == 404
    assert status(project_id="project-a").status_code == 422
    assert status().status_code == 422

    # With project_id every Episode of the task must belong to it; without, it is not checked.
    open_task(http, space_id, task_id="pm_task-2", project_id="project-b", conversation="chat-b")
    open_task(http, space_id, task_id="pm_task-2", project_id="project-a", conversation="chat-a2")
    assert status(task_id="pm_task-2", project_id="project-a").status_code == 404
    assert status(task_id="pm_task-2", project_id="project-b").status_code == 404
    assert status(task_id="pm_task-2").status_code == 200


def test_scheduler_status_aggregates_the_task_episodes(http):
    """A Task spread over Episodes: any Episode still running makes the Task run; otherwise a
    failed one makes it fail and its error is returned; memory_ids are unioned."""

    def status(task_id, project_id="project-a"):
        response = http.client.get(
            "/product/scheduler/status", params={"task_id": task_id, "project_id": project_id}
        )
        assert response.status_code == 200, response.text
        return response.json()["data"][0]

    space_id = create(http)["space_id"]
    open_task(http, space_id, task_id="running", stage=2, outcome="pending", conversation="a")
    open_task(http, space_id, task_id="running", stage=5, outcome="failed", conversation="b")
    assert status("running")["status"] == "in_progress"  # running wins over failed

    open_task(
        http,
        space_id,
        task_id="failed",
        stage=5,
        outcome="failed",
        conversation="c",
        topic_ids=["topic_kept"],
        error={"code": "EXTRACT_FAILED", "message": "model unavailable"},
    )
    open_task(http, space_id, task_id="failed", stage=5, outcome="committed",
              conversation="d", topic_ids=["topic_kept", "topic_second"])  # fmt: skip
    failed = status("failed")
    assert failed["status"] == "failed"
    project = failed["memory_views"]["project"]
    assert project["memory_ids"] == ["topic_kept", "topic_second"]
    assert project["error"] == {"code": "EXTRACT_FAILED", "message": "model unavailable"}
    assert failed["memory_views"]["updated"] == 2

    open_task(http, space_id, task_id="staged", stage=5, outcome="staged", conversation="e")
    assert status("staged")["status"] == "completed"
    assert "error" not in status("staged")["memory_views"]["project"]

    # A failure counts in any stage, an open Episode included; an empty error is not returned.
    open_task(http, space_id, task_id="open-failed", stage=0, outcome="failed",
              conversation="f", error={})  # fmt: skip
    open_failed = status("open-failed")
    assert open_failed["status"] == "failed"
    assert "error" not in open_failed["memory_views"]["project"]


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
