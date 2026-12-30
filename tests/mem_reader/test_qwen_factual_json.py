"""Regression tests for quoted text in factual memories."""

import json

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from memos.configs.llm import OpenAILLMConfig
from memos.exceptions import LLMResponseParseError
from memos.llms.openai import OpenAILLM
from memos.mem_reader.multi_modal_struct import MultiModalStructMemReader
from memos.mem_reader.simple_struct import SimpleStructMemReader


def _response(value: str) -> str:
    return json.dumps(
        {
            "memory list": [
                {"key": "Example", "memory_type": "UserMemory", "value": value, "tags": ["quote"]}
            ],
            "summary": value,
        },
        ensure_ascii=False,
    )


@pytest.fixture(params=[SimpleStructMemReader, MultiModalStructMemReader])
def reader(request):
    instance = request.param.__new__(request.param)
    instance.config = SimpleNamespace(remove_prompt_example=False)
    instance.llm = MagicMock(spec=OpenAILLM)
    instance.llm.config = OpenAILLMConfig(
        api_key="unused",
        model_name_or_path="qwen3.8-flash",
        enable_thinking=True,
        extra_body={"reasoning_effort": "medium"},
    )
    instance.general_llm = MagicMock()
    return instance


def test_preserve_generation_options_and_escaped_text(reader):
    value = 'The note says "yes". Path C:\\notes. 他说"好的"。'
    reader.llm.generate.return_value = _response(value)
    result = reader._get_llm_response("请记录笔记", None)
    assert result == json.loads(_response(value))
    reader.llm.generate.assert_called_once()
    # Forced JSON decoding can silently cut off prose at embedded quotes.
    assert reader.llm.generate.call_args.kwargs == {}
    assert reader.llm.config.extra_body == {"reasoning_effort": "medium"}


def test_repair_only_embedded_quotes_without_regenerating(reader):
    value = '请在说明中保留"周五评审"这句话，时间为"待定"。'
    reader.llm.generate.return_value = _response(value).replace('\\"', '"')
    assert reader._get_llm_response("请记录笔记", None) == json.loads(_response(value))
    reader.llm.generate.assert_called_once()


@pytest.mark.parametrize(
    "invalid",
    [
        '{"memory list": [{"key": "incomplete"}]}',
        '{"memory list": "not a list"}',
        '{"memory list": [null], "summary":""}',
        '{"memory list": []}',
        '{"memory list": []',
        '{"memory_list": []}',
        '{"memory list": [], "summary": 42}',
        '{"memory list": [], "summary": "mismatched"quote"}',
        '{"memory list": [{"key":"a","value":"b","memory_type":"UserMemory"}], "summary":""}',
        _response("  "),
        _response("ok").replace("UserMemory", "Other"),
        _response("ok").replace('["quote"]', "[1]"),
        _response('提示"保留"后文。' * 50).replace('\\"', '"'),
        '["not an object"]',
        "",
    ],
)
def test_retry_once_with_json_guidance_for_invalid_factual_response(reader, invalid):
    reader.llm.generate.side_effect = [invalid, _response("ok")]
    assert reader._get_llm_response("请记录笔记", None) == json.loads(_response("ok"))
    first, retry = reader.llm.generate.call_args_list
    original = first.args[0][-1]["content"]
    correction = retry.args[0][-1]["content"]
    assert correction.startswith(original)
    assert "JSON" in correction[len(original) :]
    assert invalid not in correction[len(original) :] or not invalid
    reader.general_llm.generate.assert_not_called()


@pytest.mark.parametrize("failure", ["not JSON", TimeoutError("timeout")])
def test_exhaustion_does_not_silently_store_source_text(reader, failure):
    reader.llm.generate.side_effect = ["not JSON", failure]
    with pytest.raises(LLMResponseParseError):
        reader._get_llm_response("请记录笔记", None)
    assert reader.llm.generate.call_count == 2


def test_other_models_keep_their_options(reader):
    reader.llm.config.model_name_or_path = "other-model"
    reader.llm.generate.return_value = '{"memory list":[], "summary":""}'
    reader._get_llm_response("note", None)
    assert reader.llm.generate.call_args.kwargs == {}


def test_first_generation_transport_error_preserves_reader_fallback(reader):
    reader.llm.generate.side_effect = TimeoutError("unavailable")
    result = reader._get_llm_response("original input", None)
    assert result["memory list"][0]["value"] == "original input"
    reader.llm.generate.assert_called_once()


def test_valid_fenced_json_and_existing_response_format_are_preserved(reader):
    options = {"response_format": {"type": "json_schema", "json_schema": {"name": "facts"}}}
    reader.llm.config.extra_body = options
    reader.llm.generate.return_value = '```json\n{"memory list":[], "summary":""}\n```'
    assert reader._get_llm_response("note", None) == {"memory list": [], "summary": ""}
    assert reader.llm.generate.call_args.kwargs == {}
    assert reader.llm.config.extra_body == options


def test_repair_does_not_change_already_escaped_quotes_or_combine_broken_fields(reader):
    value = '请保留"待定"两字，原文件名是"清单"。'
    reader.llm.generate.return_value = _response(value).replace('\\"待定\\"', '"待定"')
    assert reader._get_llm_response("note", None) == json.loads(_response(value))
    reader.llm.generate.assert_called_once()
    reader.llm.generate.reset_mock()
    reader.llm.generate.return_value = (
        '{"memory list": [], "summary": "句子"多余", "key": "另一句"}'
    )
    with pytest.raises(LLMResponseParseError):
        reader._get_llm_response("note", None)
    assert reader.llm.generate.call_count == 2


def test_quote_repair_preserves_adjacent_chinese_tags_and_embedded_code(reader):
    value = '代码示例 {"flag":"on"}，原文包含"待定"两字。'
    expected = json.loads(_response(value))
    expected["memory list"][0]["tags"] = ["示例", "原文", "代码"]
    reader.llm.generate.return_value = json.dumps(expected, ensure_ascii=False).replace(
        '\\"待定\\"', '"待定"'
    )
    assert reader._get_llm_response("note", None) == expected
    reader.llm.generate.assert_called_once()


def test_repair_quote_immediately_before_parenthetical_note(reader):
    value = '保留原文"下一次评审"（日期尚未确认）这句话。'
    reader.llm.generate.return_value = _response(value).replace('\\"', '"')
    assert reader._get_llm_response("note", None) == json.loads(_response(value))
    reader.llm.generate.assert_called_once()


@pytest.mark.parametrize(
    "value",
    [
        '提到"甲""乙"之后',
        '1）"验收"之后，负责人说 "还未确认"。',
        '备注为"待定"',
        'He called it "phase one" and "phase two".',
        '"确认"前先与"项目A"负责人核实',
        '她说："需要保留"。另有"报价"（含税）。',
    ],
)
def test_repair_preserves_literal_quote_pairs(reader, value):
    expected = json.loads(_response(value))
    expected["memory list"][0]["key"] = value
    expected["memory list"][0]["tags"] = ["方案", "甲", "乙"]
    reader.llm.generate.return_value = json.dumps(expected, ensure_ascii=False).replace('\\"', '"')
    assert reader._get_llm_response("note", None) == expected
    reader.llm.generate.assert_called_once()


@pytest.mark.parametrize(
    "bad",
    [
        '{"memory list":[],"summary":"a" "b"}',
        '{"memory list":[],"summary":"a"bad", "extra":"b"}',
        '{"memory list":[],"summary":"a"bad"}',
        '{"memory list":[],"summary":"a"bad" unfinished',
    ],
)
def test_ambiguous_or_broken_boundaries_never_fabricate_a_result(reader, bad):
    reader.llm.generate.return_value = bad
    with pytest.raises(LLMResponseParseError):
        reader._get_llm_response("note", None)
    assert reader.llm.generate.call_count == 2


@pytest.mark.parametrize(
    "value",
    [
        '记录为"通知[编号123]"。',
        '原文说"开会"。' * 12,
    ],
)
def test_repair_dense_quotes_and_bracketed_text(reader, value):
    reader.llm.generate.return_value = _response(value).replace('\\"', '"')
    assert reader._get_llm_response("note", None) == json.loads(_response(value))
    reader.llm.generate.assert_called_once()


def test_already_escaped_closing_quote_is_not_double_escaped(reader):
    value = '原话是"会后确认"'
    reader.llm.generate.return_value = _response(value).replace('\\"会', '"会')
    assert reader._get_llm_response("note", None) == json.loads(_response(value))
    reader.llm.generate.assert_called_once()


def _fine(reader):
    if isinstance(reader, MultiModalStructMemReader):
        item = SimpleNamespace(
            id="fast", memory="private input", metadata=SimpleNamespace(sources=[])
        )
        reader.save_rawfile = False
        return reader._process_string_fine([item], {})
    reader._iter_chat_windows = lambda _: [{"text": "private input", "sources": []}]
    return reader._process_chat_data([], {}, mode="fine")


@pytest.mark.parametrize(
    "bad", ['{"memory list": ["private output"', '{"summary": "private output"}']
)
def test_fine_exhaustion_warns_and_skips_only_the_failed_window(reader, bad, monkeypatch):
    from memos.mem_reader import factual_json

    log = MagicMock()
    monkeypatch.setattr(factual_json, "logger", log)
    reader.llm.generate.side_effect = [bad, bad]
    reader._make_memory_item = MagicMock()
    assert _fine(reader) == []
    assert reader.llm.generate.call_count == 2
    reader._make_memory_item.assert_not_called()
    alerts = [c for c in log.warning.call_args_list if "factual_json_degraded" in c.args[0]]
    assert len(alerts) == 1
    assert "qwen3.8-flash" in str(alerts[0])
    assert "private" not in str(alerts[0])
    assert not alerts[0].kwargs.get("exc_info")


def test_retry_transport_failure_is_not_a_json_degradation(reader):
    reader.llm.generate.side_effect = ["bad", TimeoutError("unavailable")]
    with pytest.raises(LLMResponseParseError):
        _fine(reader)


def test_valid_empty_facts_do_not_emit_degradation(reader, monkeypatch):
    from memos.mem_reader import factual_json

    log = MagicMock()
    monkeypatch.setattr(factual_json, "logger", log)
    reader.llm.generate.return_value = '{"memory list": [], "summary": ""}'
    assert _fine(reader) == []
    reader.llm.generate.assert_called_once()
    log.warning.assert_not_called()
