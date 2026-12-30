"""Main extractor thinking configuration must reach the model request unchanged."""

import json

import httpx
import openai
import pytest

from memos.api.config import APIConfig
from memos.configs.llm import OpenAILLMConfig
from memos.exceptions import ConfigurationError
from memos.llms.openai import OpenAILLM


@pytest.fixture(autouse=True)
def isolated_memreader_env(monkeypatch):
    monkeypatch.delenv("MEMRADER_ENABLE_THINKING", raising=False)
    monkeypatch.delenv("MEMRADER_REASONING_EFFORT", raising=False)
    monkeypatch.delenv("MEMREADER_GENERAL_MODEL", raising=False)
    monkeypatch.setenv("MEMREADER_ENABLE_BACKUP", "false")
    monkeypatch.setenv("MEMRADER_MODEL", "synthetic-extractor")
    monkeypatch.setenv("MEMRADER_API_KEY", "synthetic-key")
    monkeypatch.setenv("MEMRADER_API_BASE", "https://llm.example.test/v1")


@pytest.mark.parametrize("value", [None, "", " \t"])
def test_unconfigured_thinking_preserves_provider_default(monkeypatch, value):
    if value is not None:
        monkeypatch.setenv("MEMRADER_ENABLE_THINKING", value)

    config = APIConfig.get_memreader_config()["config"]
    llm = OpenAILLM.__new__(OpenAILLM)
    llm.config = OpenAILLMConfig(**config)

    assert "enable_thinking" not in config
    assert llm.config.enable_thinking is None
    assert llm._build_request_body([])["extra_body"] is None


@pytest.mark.parametrize(
    ("value", "expected"),
    [("false", False), (" FALSE ", False), ("open", True), (" OPEN ", True), ("true", True)],
)
def test_thinking_env_controls_model_request(monkeypatch, value, expected):
    monkeypatch.setenv("MEMRADER_ENABLE_THINKING", value)

    config = APIConfig.get_memreader_config()["config"]
    llm = OpenAILLM.__new__(OpenAILLM)
    llm.config = OpenAILLMConfig(**config)

    assert config["enable_thinking"] is expected
    assert llm._build_request_body([])["extra_body"] == {"enable_thinking": expected}


@pytest.mark.parametrize("value", ["flase", "closed", "1", "0"])
def test_invalid_thinking_setting_fails_explicitly(monkeypatch, value):
    monkeypatch.setenv("MEMRADER_ENABLE_THINKING", value)

    with pytest.raises(ConfigurationError, match="MEMRADER_ENABLE_THINKING"):
        APIConfig.get_memreader_config()


def test_product_reader_uses_thinking_setting(monkeypatch):
    monkeypatch.setenv("MEMRADER_ENABLE_THINKING", "false")

    reader = APIConfig.get_product_default_config()["mem_reader"]["config"]

    assert reader["llm"]["config"]["enable_thinking"] is False


def test_invalid_reasoning_effort_fails_explicitly(monkeypatch):
    monkeypatch.setenv("MEMRADER_REASONING_EFFORT", "medum")

    with pytest.raises(ConfigurationError, match="MEMRADER_REASONING_EFFORT"):
        APIConfig.get_memreader_config()


def test_effort_is_scoped_to_extractor_when_general_model_is_separate(monkeypatch):
    monkeypatch.setenv("MEMRADER_REASONING_EFFORT", "medium")
    monkeypatch.setenv("MEMREADER_GENERAL_MODEL", "synthetic-general")

    reader = APIConfig.get_product_default_config()["mem_reader"]["config"]

    assert reader["llm"]["config"]["extra_body"] == {"reasoning_effort": "medium"}
    assert "reasoning_effort" not in (reader["general_llm"]["config"].get("extra_body") or {})


@pytest.mark.parametrize(
    ("value", "expected", "effort", "expected_effort"),
    [
        (None, None, None, None),
        ("false", False, None, None),
        ("open", True, None, None),
        (None, None, "  ", None),
        (None, None, " MEDIUM ", "medium"),
        ("true", True, "low", "low"),
        ("open", True, "xhigh", "xhigh"),
        ("false", False, "medium", None),
    ],
)
def test_thinking_setting_reaches_http_body(monkeypatch, value, expected, effort, expected_effort):
    if value is not None:
        monkeypatch.setenv("MEMRADER_ENABLE_THINKING", value)
    if effort is not None:
        monkeypatch.setenv("MEMRADER_REASONING_EFFORT", effort)
    captured = {}

    def handle(request):
        captured.update(json.loads(request.content))
        return httpx.Response(
            200,
            json={
                "id": "synthetic-completion",
                "object": "chat.completion",
                "created": 0,
                "model": "synthetic-extractor",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "{}"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    config = OpenAILLMConfig(**APIConfig.get_memreader_config()["config"])
    with openai.OpenAI(
        api_key=config.api_key,
        base_url=config.api_base,
        http_client=httpx.Client(transport=httpx.MockTransport(handle)),
    ) as client:
        llm = OpenAILLM.__new__(OpenAILLM)
        llm.config = config
        llm.client = client
        llm.use_backup_client = False
        assert llm.generate([{"role": "user", "content": "Synthetic extraction input."}]) == "{}"

    if expected is None:
        assert "enable_thinking" not in captured
    else:
        assert captured["enable_thinking"] is expected
    if expected_effort is None:
        assert "reasoning_effort" not in captured
    else:
        assert captured["reasoning_effort"] == expected_effort
    assert "thinking_budget" not in captured
    assert "extra_body" not in captured
