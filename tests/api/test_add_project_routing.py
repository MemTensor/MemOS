from unittest.mock import Mock

import pytest

from pydantic import ValidationError

from memos.api.handlers.add_handler import AddHandler
from memos.api.handlers.base_handler import HandlerDependencies
from memos.api.product_models import APIADDRequest
from memos.plugins.hook_defs import H
from memos.plugins.hooks import _hooks
from memos.project_memory.add_ingestion import normalize_turns


@pytest.mark.parametrize(
    ("views", "duplicate", "runs_personal"),
    [
        (["project"], False, False),
        (["text_mem", "project"], False, True),
        (["text_mem", "project"], True, True),
    ],
)
def test_project_add_routes_in_handler(monkeypatch, views, duplicate, runs_personal):
    project = {
        "success": True,
        "status": "running",
        "task_id": "shared-task",
    }
    provider = Mock(return_value={**project, "_duplicate": duplicate})
    monkeypatch.setitem(_hooks, H.PROJECT_MEMORY_ACCEPT, [provider])
    monkeypatch.delitem(_hooks, "add.intercept", raising=False)
    monkeypatch.delitem(_hooks, "add.after", raising=False)
    component = Mock()
    handler = AddHandler(
        HandlerDependencies(
            naive_mem_cube=component,
            mem_reader=component,
            mem_scheduler=component,
            feedback_server=component,
        )
    )
    cube = Mock()
    personal = {"event": "ADD"}
    cube.add_memories.return_value = [personal]
    monkeypatch.setattr(handler, "_build_cube_view", Mock(return_value=cube))
    request = APIADDRequest.model_validate(
        {
            "user_id": "user",
            "space_ids": ["space"],
            "allow_memory_view": views,
            "messages": [{"role": "user", "content": "Save this work decision."}],
        }
    )

    response = handler.handle_add_memories(request)

    provider.assert_called_once_with(request=request)
    assert response.data == ([personal, project] if runs_personal else [project])
    if runs_personal:
        assert cube.add_memories.call_args.args[0].task_id == "shared-task"
    else:
        cube.add_memories.assert_not_called()


def test_project_add_fields_keep_only_space_ids_and_views():
    """The conversation is session_id and the Agent info.related_id: the project mixin no
    longer declares domains, agent_id, conversation_id or project_member_map."""
    fields = set(APIADDRequest.model_fields)
    assert {"space_ids", "allow_memory_view", "session_id", "info"} <= fields
    assert not {"domains", "agent_id", "conversation_id", "project_member_map"} & fields
    request = APIADDRequest.model_validate(
        {
            "user_id": "user",
            "space_ids": "space",
            "allow_memory_view": ["project"],
            "conversation_id": "chat",
            "messages": [{"role": "user", "content": "Keep the retry budget at 3."}],
        }
    )
    assert request.session_id is None
    assert request.project_view_only_flag


def test_project_only_add_ignores_unknown_parts_without_moving_attachments():
    from datetime import datetime, timezone

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "future_part", "text": "ignored"},
                {"type": "text", "text": "正文"},
                {"type": "input_audio", "input_audio": {"data": "AA==", "format": "wav"}},
            ],
        }
    ]
    payload = {"user_id": "user", "space_ids": ["space"], "messages": messages}
    request = APIADDRequest.model_validate({**payload, "allow_memory_view": ["project"]})
    [[message]] = normalize_turns(request.messages, "task", datetime.now(timezone.utc))
    assert message["content"] == "正文"
    [attachment] = message["attachments"]
    assert (attachment["part_index"], attachment["status"]) == (2, "unsupported")
    with pytest.raises(ValidationError):
        APIADDRequest.model_validate(payload)


def test_project_view_disabled_is_a_400_with_a_reason(monkeypatch):
    from memos.api.handlers import project_view

    monkeypatch.delitem(_hooks, H.PROJECT_MEMORY_ACCEPT, raising=False)
    request = APIADDRequest.model_validate(
        {"user_id": "user", "space_ids": ["space"], "allow_memory_view": ["project"]}
    )
    for call in (project_view.accept_add, project_view.require_plugin_or_400):
        with pytest.raises(project_view.ProjectHTTPError) as error:
            call(request)
        assert (error.value.status_code, error.value.reason) == (400, "PROJECT_MEMORY_DISABLED")
