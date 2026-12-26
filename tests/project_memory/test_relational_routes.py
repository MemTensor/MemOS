"""HTTP Space management, memory deletion and project routing on PostgreSQL."""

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
    plugin.on_load()  # registers the plugin's hooks: accept, delete, task status
    plugin._service = service
    acceptance = AddAcceptance(add_store, db=project_db)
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
            """INSERT INTO project_entries (id, topic_ids, space_id, entry_type, content,
                                           chat_time, user_ids)
               VALUES (%s, ARRAY[%s], %s, 'decision', 'D', now(), '{member}')""",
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
    user_id="member",
    task_id="task",
    stage=0,
    seq=(1, 1),
    topic_ids=(),
    drafts=(),
    conversation="chat",
    error=None,
):
    """Seed an Episode and its job for status aggregation cases. The outcome is derived from
    the stage, the Topic ids and the drafts (item.add_outcome), so the defaults are pending."""
    episode_id = f"episode_{uuid.uuid4().hex}"
    with http.store.transaction() as cursor:
        cursor.execute(
            """INSERT INTO episodes (id, space_id, conversation_key, message_seq_start,
                   message_seq_end, first_chat_time, last_chat_time)
               VALUES (%s, %s, %s, %s, %s, now(), now())""",
            (episode_id, space_id, conversation, seq[0], seq[1]),
        )
        cursor.execute(
            """INSERT INTO add_jobs (episode_id, space_id, conversation_key,
                   user_id, task_ids, stage, accept_time, topic_ids, drafts,
                   organize_result, error)
               VALUES (%s, %s, %s, %s, %s, %s, now(), %s, %s, %s, %s)""",
            (
                episode_id,
                space_id,
                conversation,
                user_id,
                [task_id],
                int(stage),
                list(topic_ids),
                json_value(list(drafts)),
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
    assert set(space) == {
        "space_id",
        "space_name",
        "instructions",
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
        ("get_space", {}, 404, "Space not found: nope"),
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
    assert response.json()["message"] == "space_name must not be empty"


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
    assert response.json()["data"] == {"status": "success"}
    assert topic_ids(http) == ["topic_keep"]

    cleared = post(http, "delete_memory", space_id=first)
    assert cleared.status_code == 200
    assert cleared.json()["data"] == {"status": "success"}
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
        # The status hook reports a service that cannot be built as 503, not as a raw error.
        plugin.context = {"shared": shared, "configs": {}}
        with pytest.raises(ProjectHTTPError) as unready:
            plugin._task_status("task")
        assert (unready.value.status_code, unready.value.reason) == (503, "STORE_UNAVAILABLE")
        assert "project_db" not in str(unready.value.detail)
    finally:
        reset_project_hooks()


def add(http, space_ids, *, messages=None, **extra):
    return post(
        http,
        "add",
        user_id="member",
        session_id="chat",
        allow_memory_view=["project"],
        messages=messages
        if messages is not None
        else [{"role": "user", "content": "Project notes"}],
        **({"space_ids": space_ids} if space_ids is not None else {}),
        **extra,
    )


def test_add_errors_carry_reason(http):
    missing = add(http, "no-such-space")
    assert missing.status_code == 404 and missing.json()["reason"] == "SPACE_NOT_FOUND"
    response = add(http, None)
    assert response.status_code == 422 and response.json()["reason"] == "SCOPE_REQUIRED"
    space_id = create(http)["space_id"]
    assert add(http, space_id).status_code == 200


@pytest.mark.parametrize(
    "messages",
    [
        [{"role": "user", "content": "<team_memory>old</team_memory>"}],
        [{"role": "tool", "tool_call_id": "call", "content": ""}],
        [{"role": "user", "content": " \t\n "}],
        [
            {"role": "system", "content": "Instructions"},
            {"role": "user", "content": "<team_memory>old</team_memory>"},
            {"role": "tool", "tool_call_id": "call", "content": ""},
        ],
    ],
    ids=["injection", "empty-tool-reply", "whitespace", "all-filtered"],
)
def test_add_rejects_batches_without_writable_content(http, messages):
    response = add(http, [create(http)["space_id"]], messages=messages)
    assert response.status_code == 422, response.text
    assert response.json()["reason"] == "INVALID_PARAM"
    assert response.json()["data"] is None
    with http.store.transaction(readonly=True) as cursor:
        cursor.execute(
            """SELECT EXISTS (SELECT FROM messages) AS messages,
                      EXISTS (SELECT FROM episodes) AS episodes,
                      EXISTS (SELECT FROM add_jobs) AS jobs"""
        )
        assert not any(cursor.fetchone().values())


def test_add_keeps_writable_message_after_filtering(http):
    response = add(
        http,
        [create(http)["space_id"]],
        messages=[
            {"role": "user", "content": "<team_memory>old</team_memory>"},
            {"role": "user", "content": "Project notes"},
        ],
    )
    assert response.status_code == 200, response.text
    task_id = response.json()["data"][0]["task_id"]
    status = http.client.get("/product/scheduler/status", params={"task_id": task_id})
    assert status.status_code == 200, status.text
    assert status.json()["data"][0]["memory_views"]["project"]["open_episode_messages"] == 1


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
    open_task(http, space_id, task_id="task-1", stage=5, topic_ids=["topic_shared"])
    # Personal memory has nothing for the task (core 404): the project status alone.
    core["task-1", "member"] = HTTPException(404, "not found")
    (task,) = status("task-1")["data"]
    assert task["task_id"] == "task-1" and task["status"] == "completed"
    project = task["memory_views"]["project"]
    assert project["memory_ids"] == ["topic_shared"]
    assert project["open_episode_messages"] == 0
    assert project["metrics"]["completed_at"] is not None
    assert project["error"] is None
    assert {k: task["memory_views"][k] for k in ("added", "updated", "deleted")} == {
        "added": 0,
        "updated": 1,
        "deleted": 0,
    }
    assert seen[-1]["prefer_running"] is True

    # The same add also wrote personal memory that is still running: the merged task runs.
    core["task-1", "member"] = SimpleNamespace(
        data=[{"status": "in_progress", "memory_views": {"added": 2, "updated": 1, "deleted": 0}}]
    )
    (merged,) = status("task-1")["data"]
    assert merged["status"] == "running"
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

    # Unknown to project memory: the core answers alone, as before.
    assert status("missing")["message"] == "core"
    assert "prefer_running" not in seen[-1]
    # Without task_id: the user's personal tasks.
    assert status()["message"] == "core"
    assert seen[-1]["task_id"] is None


def test_scheduler_status_without_user_id_reads_the_project_task(http, monkeypatch):
    """Without user_id, look up the project task and its metrics by task_id alone.

    An unknown task is a 404. Omitting both IDs is a 422.
    """
    import memos.api.routers.server_router as server_router

    def no_core(**_kw):
        raise AssertionError("the personal status must not be read")

    monkeypatch.setattr(
        server_router.handlers.scheduler_handler, "handle_scheduler_status", no_core
    )

    def status(**params):
        return http.client.get("/product/scheduler/status", params=params)

    space_id = create(http)["space_id"]
    accepted = add(http, space_id, task_id="pm_task-1")
    assert accepted.status_code == 200, accepted.text
    for params in ({}, {"user_id": ""}):
        response = status(task_id="pm_task-1", **params)
        assert response.status_code == 200, (params, response.text)
        (task,) = response.json()["data"]
        assert task["task_id"] == "pm_task-1" and task["status"] == "completed"
        assert task["memory_views"]["updated"] == 0
        project = task["memory_views"]["project"]
        assert project["memory_ids"] == []
        assert project["open_episode_messages"] == 1
        assert project["metrics"]["completed_at"] is None
        assert project["error"] is None

    # An unknown task: 404. No task_id: 422.
    assert status(task_id="missing").status_code == 404
    assert status().status_code == 422


@pytest.fixture
def enable_eval_status(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_ENABLE_EVAL_STATUS", "true")


@pytest.mark.usefixtures("enable_eval_status")
def test_eval_status_distinguishes_open_from_done_across_spaces(http):
    spaces = [create(http, name)["space_id"] for name in ("first", "second")]
    accepted = add(http, spaces, task_id="eval-task")
    assert accepted.status_code == 200, accepted.text

    def check(expected, stages):
        params = {"task_id": "eval-task"}
        response = http.client.get("/product/scheduler/eval_status", params=params)
        assert response.status_code == 200, response.text
        (task,) = response.json()["data"]
        assert task["status"] == expected
        assert sorted(ep["stage_name"] for ep in task["episodes"]) == stages
        legacy = http.client.get("/product/scheduler/status", params=params)
        assert legacy.json()["data"][0]["status"] == "completed"

    check("episode_open", ["EPISODE_OPEN", "EPISODE_OPEN"])
    # Simulate the two workers finishing independently, without model calls.
    for space in spaces:
        with http.store.transaction() as cursor:
            cursor.execute("UPDATE add_jobs SET stage = 5 WHERE space_id = %s", (space,))
            assert cursor.rowcount == 1
        if space == spaces[0]:
            check("episode_open", ["DONE", "EPISODE_OPEN"])
    check("completed", ["DONE", "DONE"])


def test_scheduler_status_aggregates_the_task_episodes(http):
    """A Task spread over Episodes: any Episode still running makes the Task run; otherwise a
    failed one makes it fail; memory_ids are unioned."""

    def status(task_id):
        response = http.client.get("/product/scheduler/status", params={"task_id": task_id})
        assert response.status_code == 200, response.text
        return response.json()["data"][0]

    space_id = create(http)["space_id"]
    open_task(http, space_id, task_id="running", stage=2, conversation="a")
    open_task(http, space_id, task_id="running", stage=6, conversation="b")
    running = status("running")
    assert running["status"] == "running"  # running wins over failed
    assert running["memory_views"]["project"]["metrics"]["accepted_at"] is None

    open_task(
        http,
        space_id,
        task_id="failed",
        stage=6,
        conversation="c",
        topic_ids=["topic_kept"],
        error={"code": "EXTRACT_FAILED", "message": "model unavailable"},
    )
    open_task(http, space_id, task_id="failed", stage=5,
              conversation="d", topic_ids=["topic_kept", "topic_second"])  # fmt: skip
    failed = status("failed")
    assert failed["status"] == "failed"
    project = failed["memory_views"]["project"]
    assert project["memory_ids"] == ["topic_kept", "topic_second"]
    assert failed["memory_views"]["updated"] == 2
    assert project["error"] == {"code": "EXTRACT_FAILED", "message": "model unavailable"}

    open_task(http, space_id, task_id="staged", stage=5, conversation="e",
              drafts=[{"kind": "decision"}])  # fmt: skip
    staged = status("staged")
    assert staged["status"] == "completed"
    assert staged["memory_views"]["project"]["error"] is None

    # Failed is a stage of its own (6). Empty error details are returned as null.
    open_task(http, space_id, task_id="failed-at-open", stage=6, conversation="f", error={})  # fmt: skip
    failed_at_open = status("failed-at-open")
    assert failed_at_open["status"] == "failed"
    assert failed_at_open["memory_views"]["project"]["error"] is None


def test_scheduler_status_keeps_known_acceptance_time_across_spaces(http):
    first_space = create(http, "first")["space_id"]
    second_space = create(http, "second")["space_id"]
    response = add(http, [first_space, second_space])
    assert response.status_code == 200, response.text
    (task,) = response.json()["data"]
    task_id = task["task_id"]

    def status():
        response = http.client.get("/product/scheduler/status", params={"task_id": task_id})
        assert response.status_code == 200, response.text
        (task,) = response.json()["data"]
        return task["memory_views"]["project"]["metrics"]

    accepted_at = status()["accepted_at"]
    assert accepted_at is not None
    with http.store.transaction() as cursor:
        cursor.execute(
            """UPDATE add_jobs SET organize_result = organize_result #- %s
               WHERE space_id = %s AND task_ids @> ARRAY[%s]::text[]""",
            (["task_owners", task_id, "accepted_at"], first_space, task_id),
        )
        assert cursor.rowcount == 1

    metrics = status()
    assert len(metrics["episodes"]) == 2
    assert metrics["accepted_at"] == accepted_at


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
        "Space not found: x",
        "project_id must not be empty",
        "space_name must not be empty",
        "user_id and space_ids are required when using project memory",
        "space_ids accepts at most 20 spaces",
        "space_ids must not contain null or empty values",
    ]
    assert [m for m in messages if not reason_of(m)] == []
    assert {reason_of(m) for m in messages} == {r for _, _, r in REASONS}


@pytest.mark.parametrize(
    ("members", "status"), [("alice", 200), (["alice"], 422), (["alice", "bob"], 422), ([], 422)]
)
def test_project_add_member_contract(http, members, status):
    space = create(http)["space_id"]
    response = http.client.post(
        "/product/add",
        json={
            "allow_memory_view": ["project"],
            "messages": [{"role": "user", "content": "Record this decision."}],
            "user_id": members,
            "project_id": "project-a",
            "space_ids": [space],
            "task_id": "evidence-members",
        },
    )
    assert response.status_code == status, response.text


def test_scheduler_status_recovers_only_published_bindings_of_failed_formation(http):
    space = create(http)["space_id"]
    eid = open_task(http, space, stage=5, drafts=[{"kind": "decision"}])
    public, reserved, sibling = "topic_public", "topic_reserved", "topic_sibling"
    for tid in (public, reserved, sibling):
        add_topic(http, tid, space)
    plan = {
        "attachment": {"owner": eid, "created_topic_ids": [public, reserved, sibling]},
        "assignments": [
            {"topic": {"id": tid}, "episodes": [{"id": member}]}
            for tid, member in ((public, eid), (reserved, eid), (sibling, "other"))
        ],
    }
    with http.store.transaction() as cur:
        cur.execute("UPDATE episodes SET topic_ids=%s WHERE id=%s", ([public, reserved], eid))
        cur.execute(
            "UPDATE topics SET extra=jsonb_build_object('created_by_episode_id', %s::text)",
            (eid,),
        )
        cur.execute(
            "UPDATE topics SET extra=extra || jsonb_build_object('committed_at', now()) WHERE id<>%s",
            (reserved,),
        )
        cur.execute(
            "UPDATE add_jobs SET organize_result=organize_result || %s WHERE episode_id=%s",
            (
                json_value(
                    {
                        "formation_plan": plan,
                        "formation_run": {
                            "failures": 3,
                            "reason": "MODEL_CALL_FAILED",
                            "records": {"private": True},
                        },
                    }
                ),
                eid,
            ),
        )
    response = http.client.get("/product/scheduler/status", params={"task_id": "task"})
    assert response.status_code == 200
    (result,) = response.json()["data"]
    assert result["status"] == "failed"
    project = result["memory_views"]["project"]
    assert project["memory_ids"] == [public]
    assert project["error"] == {"reason": "MODEL_CALL_FAILED"}
