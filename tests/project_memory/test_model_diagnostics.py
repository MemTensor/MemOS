"""Check operation-level diagnostics independently from scheduler retry policy."""

import json

from unittest.mock import Mock, patch

import pytest
import requests

from memos.context.context import model_log_context
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_memory.add_boundary import judge_switch
from memos.project_memory.judge import JevBackend, LLMBackend, ModelError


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
