"""Check operation-level diagnostics independently from scheduler retry policy."""

import json

from unittest.mock import Mock, patch

import pytest
import requests

from memos.context.context import model_log_context
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_memory import add_merge
from memos.project_memory.add_boundary import judge_switch
from memos.project_memory.entry_checkpoint import checkpoints
from memos.project_memory.judge import (
    JevBackend,
    LLMBackend,
    ModelError,
    ModelOutputError,
    ModelRequestError,
)


@pytest.mark.parametrize(
    ("scope", "result", "category", "kind"),
    [
        ("episode.metadata", TimeoutError("private-text"), "request_timeout", "ModelRequestError"),
        (
            "episode.extract.decision",
            ConnectionError("private-text"),
            "request",
            "ModelRequestError",
        ),
        ("dec.status", '{"private-text":', "parse", "ModelOutputError"),
        ("dec.status", '{"private-text":1,"private-text":2}', "parse", "ModelOutputError"),
        ("episode.summary", "private-text", "parse", "ModelOutputError"),
        ("exp.merge", "{}", "parse", "ModelOutputError"),
    ],
)
def test_provider_and_invalid_output_are_distinct_and_redacted(
    caplog, scope, result, category, kind
):
    llm = Mock()
    llm.generate.side_effect = [result, result]
    with (
        caplog.at_level("INFO"),
        model_log_context(scene="extract", episode_id="ep", task_id="task", token="private-token"),
        pytest.raises(ModelError) as caught,
    ):
        LLMBackend(llm).generate(scope, "private-text", {})
    assert type(caught.value).__name__ == kind
    assert "private-text" not in caplog.text + str(caught.value)
    assert "private-token" not in caplog.text
    lines = [r.message for r in caplog.records if "event=model_issue" in r.message]
    assert len(lines) == 2
    for n, line in enumerate(lines, 1):
        assert f"category={category}" in line and f"scope={scope}" in line
        assert "stage=extract" in line and "episode_id=ep" in line and "task_id=task" in line
        assert f"call_attempt={n}" in line
        assert "action=retry" in line if n == 1 else "action=propagate" in line
    if result == '{"private-text":':
        assert "line=1" in lines[0] and "column=17" in lines[0]


@pytest.mark.parametrize(
    "failure", [requests.Timeout("private-text"), json.JSONDecodeError("private-text", "", 0)]
)
def test_jev_failure_has_no_response_or_credentials(caplog, failure):
    with patch("memos.project_memory.judge.requests.post") as post, caplog.at_level("INFO"):
        if isinstance(failure, requests.Timeout):
            post.side_effect = failure
        else:
            post.return_value.json.side_effect = failure
        with pytest.raises(ModelError) as caught:
            JevBackend("https://invalid/?key=private-text").answer("dec.select", {}, {})
    assert "private-text" not in caplog.text + str(caught.value)
    assert "scope=dec.select" in caplog.text
    assert (
        "category=request_timeout" in caplog.text
        if isinstance(failure, requests.Timeout)
        else "category=parse" in caplog.text
    )


def test_lease_fence_does_not_retry_backend():
    llm = Mock()
    llm.generate.side_effect = LeaseLostError("lost claim")
    with pytest.raises(LeaseLostError):
        LLMBackend(llm).generate("dec.status", "private-text", {})
    assert llm.generate.call_count == 1


def test_switch_fallback_never_includes_exception_text(caplog):
    hub = Mock()
    hub.judge.side_effect = ModelError("private-text")
    with caplog.at_level("INFO"):
        assert not judge_switch(hub, [{}, {}], None).starts
    assert "private-text" not in caplog.text
    assert "scope=episode.switch" in caplog.text and "action=fallback" in caplog.text


@pytest.mark.parametrize("mode", ["success", "error", "backup"])
def test_project_model_timer_and_adapter_never_log_payloads(caplog, mode):
    from memos.llms.openai import OpenAILLM

    llm = Mock()
    llm.generate = OpenAILLM.generate.__get__(llm)
    llm.use_backup_client = mode == "backup"
    llm._build_request_body.return_value = {"model": "test", "messages": ["private-prompt"]}
    llm._parse_response.return_value = '{"ok":true}'
    response = Mock(usage=None)
    response.model_dump_json.return_value = "private-response"
    with (
        patch("memos.llms.openai.rate_limit.create_completion") as request,
        caplog.at_level("INFO"),
    ):
        request.side_effect = (
            [response] if mode == "success" else [ConnectionError("private-error"), response]
        )
        with model_log_context(scene="organize_entries", episode_id="ep", token="private-token"):
            backend = LLMBackend(llm, retries=0)
            if mode == "error":
                with pytest.raises(ModelError):
                    backend.generate("dec.status", "private-prompt", None)
            else:
                assert backend.generate("dec.status", "private-prompt", None) == {"ok": True}
    assert "private-" not in caplog.text
    assert "scope=dec.status" in caplog.text and "episode_id=ep" in caplog.text
    assert "[TIMER_WITH_STATUS]" in caplog.text
    if mode == "error":
        assert "ConnectionError" in caplog.text
    response.model_dump_json.assert_not_called()


@pytest.mark.parametrize(
    ("reply", "category"),
    [
        (ValueError("private-service"), "request"),
        (TimeoutError("private-request"), "request_timeout"),
        ([["private-value"]], "validation"),
        ([], "validation"),
    ],
)
def test_summary_embedding_diagnostics_split_failed_requests_and_invalid_vectors(
    reply, category, caplog
):
    from memos.project_memory.add_index import summary_vector
    from memos.project_memory.judge import model_failure_category

    with (
        model_log_context(scene="extract", episode_id="ep"),
        caplog.at_level("INFO"),
        pytest.raises(ModelError) as caught,
    ):
        summary_vector(Mock(side_effect=[reply]), "private-summary", 3)
    assert model_failure_category(caught.value) == (
        "validation" if category == "validation" else "request"
    )
    assert "scope=embedding.summary" in caplog.text and f"category={category}" in caplog.text
    assert "episode_id=ep" in caplog.text and "count=1" in caplog.text
    assert "private-" not in caplog.text + str(caught.value)


def test_embedding_does_not_reclassify_loss_of_ownership():
    from memos.project_memory.add_index import summary_vector

    with pytest.raises(LeaseLostError):
        summary_vector(Mock(side_effect=LeaseLostError("lost")), "private-summary", 3)


@pytest.mark.parametrize(
    ("kind", "op"), [("decision", "plan_status"), ("experience", "prepare_experiences")]
)
def test_per_lane_diagnostics_distinguish_invalid_output_from_outage(monkeypatch, kind, op, caplog):
    monkeypatch.setattr(add_merge, op, Mock(side_effect=ModelOutputError("private-output")))
    episode = {
        "space_id": "sp",
        "id": "ep",
        "drafts": [{"draft_id": "draft", "kind": kind, "authors": ["test"], "content": "test"}],
    }
    plan = {
        "space_id": "sp",
        "episode_id": "ep",
        "staging": {},
        "formation": None,
        "assignments": [],
        "staged_updates": [],
        "warnings": [],
        "staging_episode": episode,
    }
    with checkpoints({}, Mock()), caplog.at_level("INFO"):
        changes = add_merge.prepare_merge(Mock(), plan)
    assert changes["model_failures"][0]["reason"] == "model_call_failed"
    assert f"scope=merge.{kind}" in caplog.text and "category=parse" in caplog.text
    assert "count=1" in caplog.text and "private-output" not in caplog.text


def test_metadata_and_segment_fallback_include_the_failed_operation(caplog):
    from memos.project_memory.add_boundary import judge_segment
    from tests.project_memory.test_add_metadata import Writer, _episodes, _topic

    hub = Mock()
    hub.judge.side_effect = ModelError("private-error")
    with caplog.at_level("INFO"):
        judge_segment(hub, [{}, {}], 0, None)
        add_merge.topic_metadata(
            Writer(ModelRequestError("private-http"), {"foo": "private-answer"}),
            _topic(),
            _episodes(),
        )
    assert "scope=episode.switch" in caplog.text
    lines = [r.message for r in caplog.records if "scope=episode.metadata" in r.message]
    assert "category=request" in lines[0] and "action=retry" in lines[0]
    assert "category=validation" in lines[1] and "action=fallback" in lines[1]
    assert "private-" not in caplog.text


def test_experience_relevance_failure_logs_only_the_bypass(caplog):
    from memos.project_memory.merge_common import rejected_keys

    unavailable = Mock(side_effect=ModelError("private-response"))
    with caplog.at_level("INFO"):
        assert rejected_keys(unavailable, "exp.relevant", {}, {"private-id": {}}) == set()
    assert "scope=exp.relevant" in caplog.text and "action=fallback" in caplog.text
    assert "count=1" in caplog.text and "private-" not in caplog.text
