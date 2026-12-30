"""Regression tests for repeated preference source windows."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from memos.mem_reader.read_pref_memory.process_preference_memory import (
    process_preference_fine,
)
from memos.memories.textual.item import SourceMessage
from memos.types.general_types import UserContext


class _SpyLLM:
    def __init__(self) -> None:
        self.prompts: list[str] = []

    def generate(self, messages, *args, **kwargs) -> str:
        self.prompts.append(messages[0]["content"])
        return "[]"


def _run(monkeypatch, items, llm, user_id):
    monkeypatch.setenv("ENABLE_PREFERENCE_MEMORY", "true")
    return process_preference_fine(
        items,
        {"user_id": "x", "session_id": "s"},
        llm=llm,
        embedder=None,
        user_context=UserContext(user_id=user_id),
    )


def _window(text, message_id=None):
    source = SourceMessage(role="user", message_id=message_id, content=text, lang="zh")
    return SimpleNamespace(memory="fragment", metadata=SimpleNamespace(sources=[source]))


@pytest.mark.parametrize("message_id", [None, "m1"])
def test_split_windows_with_identical_source_only_extract_explicit_once(monkeypatch, message_id):
    spy = _SpyLLM()
    windows = [_window("整理材料时请保留页码。", message_id) for _ in range(2)]
    _run(monkeypatch, windows, spy, "u")
    assert len(spy.prompts) == 1
    assert "explicit_preference" in spy.prompts[0]


def test_single_message_keeps_explicit_and_distinct_sources(monkeypatch):
    spy = _SpyLLM()
    _run(monkeypatch, [_window("我喜欢雨天", "1"), _window("我喜欢雨天", "2")], spy, "u")
    assert len(spy.prompts) == 2
    assert all("explicit_preference" in p for p in spy.prompts)


def test_different_source_text_is_never_deduplicated_by_id_alone(monkeypatch):
    spy = _SpyLLM()
    _run(monkeypatch, [_window("我喜欢雨天", "1"), _window("我喜欢晴天", "1")], spy, "u")
    assert len(spy.prompts) == 2
    assert any("雨天" in p for p in spy.prompts)
    assert any("晴天" in p for p in spy.prompts)


def test_repeated_window_with_multiple_turns_still_calls_both_extractors(monkeypatch):
    spy = _SpyLLM()
    item = _window("我选第一种。", "1")
    item.metadata.sources.extend(_window("这回也选第一种。", "2").metadata.sources)
    _run(monkeypatch, [item, item], spy, "u")
    assert len(spy.prompts) == 2
    assert sum("implicit_preference" in p for p in spy.prompts) == 1


def test_single_source_transcript_preserves_implicit_extraction(monkeypatch):
    spy = _SpyLLM()
    _run(monkeypatch, [_window("我选甲。\nassistant: 明天呢？\nuser: 明天也选甲。")], spy, "u")
    assert len(spy.prompts) == 2
