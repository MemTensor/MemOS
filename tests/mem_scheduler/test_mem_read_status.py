"""Exercise the real mem-read entry point and dispatcher in one process."""

import threading

from types import SimpleNamespace
from unittest.mock import MagicMock, call

import pytest

from memos.exceptions import MemOSError
from memos.mem_scheduler.schemas.message_schemas import ScheduleMessageItem
from memos.mem_scheduler.task_schedule_modules.dispatcher import SchedulerDispatcher
from memos.mem_scheduler.task_schedule_modules.handlers.mem_read_handler import (
    MemReadMessageHandler,
)
from memos.memories.textual.tree import TreeTextMemory


def _dispatch():
    cube = SimpleNamespace(text_mem=MagicMock(spec=TreeTextMemory))
    handler = MemReadMessageHandler.__new__(MemReadMessageHandler)
    handler.scheduler_context = SimpleNamespace(get_mem_cube=lambda: cube, services=MagicMock())
    dispatcher = SchedulerDispatcher.__new__(SchedulerDispatcher)
    dispatcher.status_tracker = MagicMock()
    dispatcher.metrics = MagicMock()
    dispatcher.submit_web_logs = None
    dispatcher.memos_message_queue = None
    dispatcher._task_lock = threading.Lock()
    dispatcher._running_tasks = {}
    return handler, dispatcher


def _msg(name):
    return ScheduleMessageItem(
        item_id=name,
        task_id=name,
        label="mem_read",
        content='["raw"]',
        user_id="u",
        mem_cube_id="c",
        info={},
    )


def test_mixed_read_batch_only_fails_unprocessed_items(monkeypatch):
    handler, dispatcher = _dispatch()

    def process(task_id, info, **kwargs):
        if task_id == "broken":
            raise ValueError("private content")
        return task_id == "ok"

    monkeypatch.setattr(handler, "_process_memories_with_reader", process)
    run = dispatcher._create_task_wrapper(handler, MagicMock())
    with pytest.raises(MemOSError) as error:
        run([_msg(key) for key in ("ok", "parse", "broken")])
    assert "private content" not in str(error.value)
    tracker = dispatcher.status_tracker
    assert tracker.task_completed.call_args_list == [call(task_id="ok", user_id="u")]
    assert sorted(c.kwargs["task_id"] for c in tracker.task_failed.call_args_list) == [
        "broken",
        "parse",
    ]


def test_failed_read_not_reported_as_complete(monkeypatch):
    handler, dispatcher = _dispatch()
    monkeypatch.setattr(handler, "_process_memories_with_reader", lambda **kwargs: False)
    run = dispatcher._create_task_wrapper(handler, MagicMock())
    with pytest.raises(MemOSError):
        run([_msg("bad")])
    dispatcher.status_tracker.task_completed.assert_not_called()
    dispatcher.status_tracker.task_failed.assert_called_once()


def test_unexpected_batch_failure_does_not_complete_or_skip_other_groups(monkeypatch):
    handler, dispatcher = _dispatch()
    bad = _msg("bad")
    ok = _msg("ok")
    ok.mem_cube_id = "other"
    seen = []

    def batch_handler(user_id, mem_cube_id, batch):
        seen.append(mem_cube_id)
        if mem_cube_id == "c":
            raise ValueError("internal detail")

    monkeypatch.setattr(handler, "batch_handler", batch_handler)
    with pytest.raises(MemOSError):
        dispatcher._create_task_wrapper(handler, MagicMock())([bad, ok])
    assert sorted(seen) == ["c", "other"]
    dispatcher.status_tracker.task_completed.assert_called_once_with(task_id="ok", user_id="u")
    assert dispatcher.status_tracker.task_failed.call_args.kwargs["task_id"] == "bad"


def test_parser_exhaustion_preserves_fast_memory_and_marks_failure():
    from memos.exceptions import LLMResponseParseError

    handler, dispatcher = _dispatch()
    text = handler.scheduler_context.get_mem_cube().text_mem
    reader = MagicMock()
    reader.graph_db = None
    reader.fine_transfer_simple_mem.side_effect = LLMResponseParseError("invalid JSON")
    handler.scheduler_context.get_mem_reader = lambda: reader
    with pytest.raises(MemOSError):
        dispatcher._create_task_wrapper(handler, MagicMock())([_msg("exhausted")])
    reader.fine_transfer_simple_mem.assert_called_once()
    text.add.assert_not_called()
    text.delete.assert_not_called()
    text.soft_delete.assert_not_called()
    dispatcher.status_tracker.task_completed.assert_not_called()
    dispatcher.status_tracker.task_failed.assert_called_once()


@pytest.mark.parametrize("version", ["on", "off"])
@pytest.mark.parametrize("multimodal", [True, False])
def test_degraded_window_completes_and_keeps_only_its_raw_and_binding(version, multimodal):
    from memos.llms.openai import OpenAILLM
    from memos.mem_reader.multi_modal_struct import MultiModalStructMemReader
    from memos.mem_reader.simple_struct import SimpleStructMemReader
    from memos.types.general_types import UserContext

    handler, dispatcher = _dispatch()
    text = handler.scheduler_context.get_mem_cube().text_mem
    cls = MultiModalStructMemReader if multimodal else SimpleStructMemReader
    reader = cls.__new__(cls)
    reader.llm = MagicMock(spec=OpenAILLM)
    reader.llm.config = SimpleNamespace(model_name_or_path="qwen3.8-flash")
    reader.config = SimpleNamespace(remove_prompt_example=False)
    reader.graph_db = None
    reader.general_llm = MagicMock()
    reader.searcher = None
    reader.oss_config = None
    reader.skills_dir_config = None
    reader.memory_version_switch = version
    reader.save_rawfile = False
    reader.embedder = SimpleNamespace(embed=lambda _: [None])
    reader.multi_modal_parser = SimpleNamespace(process_transfer=lambda *a, **kw: [])
    handler.scheduler_context.get_mem_reader = lambda: reader

    def generate(messages):
        prompt = messages[-1]["content"]
        if "bad-window" in prompt:
            return '{"memory list": ['
        if "empty-window" in prompt:
            return '{"memory list":[],"summary":""}'
        return (
            '{"memory list":[{"key":"note","value":"saved","tags":[],'
            '"memory_type":"UserMemory"}],"summary":""}'
        )

    reader.llm.generate.side_effect = generate
    binding = "11111111-1111-1111-1111-111111111111"

    def get_raw(key, **kwargs):
        node = reader._make_memory_item(
            key + "-window",
            {"user_id": "u"},
            "LongTermMemory",
            sources=[],
            background=f"[working_binding:{binding}]" if key == "bad" else "",
            need_embed=False,
        )
        node.id = key
        return node

    text.get.side_effect = get_raw
    text.add.side_effect = lambda items, **kw: [i.id for i in items]
    text.memory_manager = MagicMock()
    msg = _msg("mixed")
    msg.content = '["bad", "ok", "empty"]'
    msg.user_context = UserContext(user_id="u")
    dispatcher._create_task_wrapper(handler, MagicMock())([msg])
    assert reader.llm.generate.call_count == 4
    dispatcher.status_tracker.task_completed.assert_called_once_with(task_id="mixed", user_id="u")
    dispatcher.status_tracker.task_failed.assert_not_called()
    text.add.assert_called_once()
    assert [i.memory for i in text.add.call_args.args[0]] == ["saved"]
    cleanup = text.soft_delete if version == "on" else text.delete
    cleanup.assert_called_once()
    assert set(cleanup.call_args.args[0]) == {"ok", "empty"}
