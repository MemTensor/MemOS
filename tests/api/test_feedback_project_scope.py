"""Exercise /product/add feedback through actual cube, scheduler and feedback handlers."""

from unittest.mock import Mock

import pytest

from memos.api.handlers.add_handler import AddHandler
from memos.api.handlers.base_handler import HandlerDependencies
from memos.api.product_models import APIADDRequest
from memos.mem_feedback.simple_feedback import SimpleMemFeedback
from memos.mem_feedback.utils import make_mem_item
from memos.mem_scheduler.schemas.message_schemas import ScheduleMessageItem
from memos.mem_scheduler.task_schedule_modules.handlers.feedback_handler import (
    FeedbackMessageHandler,
)


@pytest.mark.parametrize("mode", ["sync", "async"])
@pytest.mark.parametrize("with_history", [False, True])
def test_add_feedback_preserves_project_through_write(mode, with_history):
    cube = Mock()
    scheduler = Mock()
    server = SimpleMemFeedback.__new__(SimpleMemFeedback)
    server._generate_answer = Mock(return_value="")
    server._keyword_replace_judgement = Mock(return_value=None)
    server._feedback_judgement = Mock(
        return_value=[
            {"validity": "true", "corrected_info": "I prefer tea.", "key": "Drink", "tags": []}
        ]
    )
    server._retrieve = Mock(return_value=[])
    server._batch_embed = Mock(side_effect=lambda texts: [[] for _ in texts])
    server.mem_reader = Mock()
    server.mem_reader.get_memory.return_value = [[make_mem_item("I prefer tea.", type="fine")]]
    server.memory_manager = Mock()
    server.memory_manager.add.side_effect = lambda items, **kw: [m.id for m in items]
    handler = AddHandler(
        HandlerDependencies(
            naive_mem_cube=cube,
            mem_scheduler=scheduler,
            mem_reader=server.mem_reader,
            feedback_server=server,
        )
    )
    request = APIADDRequest(
        user_id="user",
        project_id="project-a",
        session_id="session",
        async_mode=mode,
        is_feedback=True,
        writable_cube_ids=["cube"],
        task_id="task",
        messages=[{"role": "user", "content": "I prefer tea."}],
        chat_history=[{"role": "user", "content": "Coffee?"}] if with_history else [],
        info={"project_id": "untrusted", "agent_id": "assistant"},
    )
    handler.handle_add_memories(request)
    if mode == "async":
        (message,) = scheduler.submit_messages.call_args.kwargs["messages"]
        context = Mock()
        context.get_feedback_server.return_value = server
        FeedbackMessageHandler(context).process_single_feedback(
            ScheduleMessageItem.from_dict(message.to_dict())
        )
    server.memory_manager.add.assert_called_once()
    (item,) = server.memory_manager.add.call_args.args[0]
    assert item.metadata.project_id == "project-a"


def test_async_feedback_fans_out_once_per_cube_and_carries_project():
    scheduler = Mock()
    handler = AddHandler(
        HandlerDependencies(
            naive_mem_cube=Mock(),
            mem_scheduler=scheduler,
            mem_reader=Mock(),
            feedback_server=Mock(),
        )
    )
    handler.handle_add_memories(
        APIADDRequest(
            user_id="user",
            project_id="p1",
            is_feedback=True,
            async_mode="async",
            writable_cube_ids=["cube1", "cube1", "cube2"],
            messages=[{"role": "user", "content": "I prefer tea."}],
        )
    )
    messages = [c.kwargs["messages"][0] for c in scheduler.submit_messages.call_args_list]
    assert [(m.mem_cube_id, m.user_context.project_id) for m in messages] == [
        ("cube1", "p1"),
        ("cube2", "p1"),
    ]


def test_legacy_queue_message_does_not_take_project_from_custom_info():
    context = Mock()
    message = ScheduleMessageItem(
        user_id="user",
        mem_cube_id="cube",
        label="mem_feedback",
        content='{"feedback_content": "Tea.", "info": {"project_id": "untrusted"}}',
    )
    FeedbackMessageHandler(context).process_single_feedback(message)
    call = context.get_feedback_server.return_value.process_feedback.call_args
    assert call.kwargs["project_id"] is None
