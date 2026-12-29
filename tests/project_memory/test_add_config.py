"""Shared Add defaults must agree across direct and scheduled calls."""

from inspect import signature

from memos.project_memory import config
from memos.project_memory.add_boundary import CloseRules
from memos.project_memory.add_chunks import ChunkSettings
from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.add_queue.steps.common import StepContext
from memos.project_memory.add_runtime import RuntimeSettings


def test_window_defaults_and_runtime_overrides(monkeypatch):
    assert RuntimeSettings is config.RuntimeSettings
    for key in ("input_budget", "experience_extra_budget"):
        expected = getattr(RuntimeSettings(), key)
        assert signature(extract_episode).parameters[key].default == expected
        assert getattr(StepContext(None, None), key) == expected
    monkeypatch.setenv("PROJECT_MEMORY_INPUT_BUDGET", "1536")
    assert RuntimeSettings.from_env().input_budget == 1536
    assert config.extraction_chars(1536) == 3072
    assert config.extraction_chars(1) == 256


def test_episode_limits_are_independent_of_extraction(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_EPISODE_MAX_TOKENS", "17")
    assert CloseRules.from_env().max_characters == 34
    assert CloseRules().max_characters == 2 * config.EPISODE_MAX_TOKENS
    assert ChunkSettings() == ChunkSettings.from_limits()
