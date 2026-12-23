import json
import os
import time

import pytest

from memos.project_memory.config import JEV_GROUPS, jev_config, jev_configs
from memos.project_memory.judge import (
    NO,
    UNSURE,
    YES,
    Answer,
    JevBackend,
    LLMBackend,
    ModelError,
    ModelHub,
)


def _clear_jev_env(monkeypatch):
    for key in list(os.environ):
        if key.startswith("PROJECT_MEMORY_JEV_"):
            monkeypatch.delenv(key, raising=False)


class FakeLLM:
    """The minimal BaseLLM shape ModelHub uses: generate(messages) -> JSON text."""

    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def generate(self, messages):
        self.calls.append(messages)
        return json.dumps(self.payload, ensure_ascii=False)


class FakeJev:
    def __init__(self, answers=None, error=None):
        self.answers = answers or {}
        self.error = error
        self.calls = []

    def answer(self, scope, state, questions):
        self.calls.append((scope, state, dict(questions)))
        if self.error:
            raise self.error
        return {q: Answer(q, self.answers.get(q, UNSURE)) for q in questions}

    def generate(self, scope, prompt, inputs, placeholders=None):
        raise ModelError("Jev does not generate")


def _judge_llm(answers):
    return FakeLLM({"answers": {q: {"noul": 0.9} for q in answers}})


@pytest.mark.parametrize(
    "scope",
    ["episode.assign", "dec.select", "dec.gate", "episode.gate.timeline", "unknown"],
)
def test_no_implicit_llm_judgment_for_unavailable_or_retired_scopes(scope):
    llm = _judge_llm(["a"])
    hub = ModelHub(llm=llm, jev={})
    with pytest.raises(ModelError):
        hub.judge(scope, {}, {"a": {"type": "choice", "criteria": {"reject": "skip"}}})
    assert not llm.calls


def test_write_always_goes_to_the_llm_even_with_jev():
    llm = FakeLLM({"ok": True})
    jev = FakeJev()
    hub = ModelHub(llm=llm, jev=jev)
    assert hub.write("episode.extract", "prompt", {}) == {"ok": True}
    assert jev.calls == []


def test_a_mapped_scope_goes_to_its_group_and_not_the_llm():
    llm = _judge_llm(["a"])
    jev = FakeJev({"a": YES})
    hub = ModelHub(llm=llm, jev=jev)
    out = hub.judge("episode.switch", {}, {"a": {"type": "noul"}})
    assert out["a"].value == YES
    assert [call[0] for call in jev.calls] == ["episode.switch"]
    assert llm.calls == []


@pytest.mark.parametrize("answers", [None, [], {"a": "yes"}, {"a": Answer("a", "bad")}])
def test_malformed_screening_response_is_uncertain(answers):
    from unittest.mock import Mock

    llm = _judge_llm(["a"])
    jev = Mock()
    jev.answer.return_value = answers
    hub = ModelHub(llm=llm, jev=jev)
    assert hub.judge("episode.chatter", {}, {"a": {"type": "noul"}})["a"].value == UNSURE
    assert not llm.calls


def test_a_routing_hint_is_not_sent_to_the_backend():
    jev = FakeJev({"a": YES})
    hub = ModelHub(llm=_judge_llm(["a"]), jev=jev)
    hub.judge("episode.switch", {}, {"a": {"type": "noul", "route": "jev"}})
    assert "route" not in jev.calls[0][2]["a"]


def test_jev_failure_skips_the_llm_judge():
    llm = _judge_llm(["a"])
    jev = FakeJev(error=ModelError("jev is down"))
    hub = ModelHub(llm=llm, jev=jev)
    out = hub.judge("episode.switch", {}, {"a": {"type": "noul"}})
    assert out["a"].value == UNSURE
    assert len(jev.calls) == 1 and not llm.calls


def test_a_group_marked_unsure_falls_back_without_the_llm():
    llm = _judge_llm(["a"])
    jev = FakeJev(error=ModelError("down"))
    hub = ModelHub(llm=llm, jev=jev)
    out = hub.judge("episode.chatter", {}, {"a": {"type": "noul"}})
    assert out["a"].value == UNSURE
    assert llm.calls == []


def test_group_backends_are_selected_by_scope():
    segment = FakeJev({"a": YES})
    merge = FakeJev({"a": NO})
    hub = ModelHub(llm=_judge_llm(["a"]), jev={"segment": segment, "merge.experience": merge})
    assert hub.judge("episode.switch", {}, {"a": {"type": "noul"}})["a"].value == YES
    assert hub.judge("exp.relevant", {}, {"a": {"type": "noul"}})["a"].value == NO
    assert segment.calls[0][0] == "episode.switch"
    assert merge.calls[0][0] == "exp.relevant"


@pytest.mark.parametrize(
    "scope",
    ["exp.relevant", "episode.switch", "episode.boundary", "episode.chatter"],
)
def test_unconfigured_prefilter_skips_llm(scope):
    llm = _judge_llm(["a"])
    hub = ModelHub(llm=llm, jev={"topic": FakeJev()})
    assert hub.judge(scope, {}, {"a": {"type": "noul"}})["a"].value == UNSURE
    assert not llm.calls


def test_consecutive_failures_open_the_group_until_the_cooldown_ends(monkeypatch):
    import memos.project_memory.judge as judge_module

    jev = FakeJev(error=ModelError("down"))
    hub = ModelHub(llm=_judge_llm(["a"]), jev=jev)
    for _ in range(judge_module.JEV_FAILURES_BEFORE_OPEN):
        hub.judge("episode.switch", {}, {"a": {"type": "noul"}})
    opened = len(jev.calls)
    hub.judge("episode.switch", {}, {"a": {"type": "noul"}})
    assert len(jev.calls) == opened  # the group is open: no request is sent
    # Once the cooldown is over the group is tried again.
    later = time.monotonic() + judge_module.JEV_COOLDOWN_SECONDS + 1
    monkeypatch.setattr(judge_module.time, "monotonic", lambda: later)
    hub.judge("episode.switch", {}, {"a": {"type": "noul"}})
    assert len(jev.calls) == opened + 1


def test_jev_backend_maps_probabilities_and_choices(monkeypatch):
    recorded = []

    def post(url, json=None, headers=None, timeout=None):
        recorded.append((url, json, headers, timeout))

        class Response:
            status_code = 200

            def raise_for_status(self):
                return None

            def json(self):
                return {
                    "answers": {
                        "高": {"noul": 0.91},
                        "低": {"noul": 0.05},
                        "中": {"noul": 0.5},
                        "选": {"choice": "b", "confidence": 0.42},
                        "定": {"choice": "a"},
                        "怪": {"choice": "b", "confidence": "high"},
                        "坏": {"choice": "z"},
                    }
                }

        return Response()

    import memos.project_memory.judge as judge_module

    monkeypatch.setattr(judge_module.requests, "post", post)
    backend = JevBackend("https://jev.invalid/judge", api_key="k", model="jev-1", timeout=3.0)
    questions = {
        "高": {"type": "noul"},
        "低": {"type": "noul"},
        "中": {"type": "noul"},
        "选": {"type": "choice", "criteria": {"a": {}, "b": {}}},
        "定": {"type": "choice", "criteria": {"a": {}, "b": {}}},
        "怪": {"type": "choice", "criteria": {"a": {}, "b": {}}},
        "坏": {"type": "choice", "criteria": {"a": {}, "b": {}}},
    }
    out = backend.answer("exp.relevant", {"s": 1}, questions)
    assert {k: v.value for k, v in out.items()} == {
        "高": YES,
        "低": NO,
        "中": UNSURE,
        "选": "b",
        "定": "a",
        "怪": "b",
        "坏": "",
    }
    # A choice backend may say how sure it is; a missing or unusable value means "sure enough".
    assert out["选"].confidence == 0.42
    assert out["定"].confidence is None
    assert out["怪"].confidence is None
    [(url, body, headers, timeout)] = recorded
    assert url == "https://jev.invalid/judge"
    assert body["model"] == "jev-1" and body["scope"] == "exp.relevant"
    assert body["questions"] == questions
    assert headers["Authorization"] == "Bearer k"
    assert timeout == 3.0


def test_jev_backend_raises_model_error_on_http_failure(monkeypatch):
    import memos.project_memory.judge as judge_module

    def post(*args, **kwargs):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(judge_module.requests, "post", post)
    backend = JevBackend("https://jev.invalid/judge")
    with pytest.raises(ModelError):
        backend.answer("q", {}, {"a": {"type": "noul"}})


def test_jev_backend_refuses_to_generate():
    with pytest.raises(ModelError):
        JevBackend("https://jev.invalid").generate("q", "prompt", {})


def test_jev_config_reads_environment(monkeypatch):
    for key in ("PROJECT_MEMORY_JEV_URL", "PROJECT_MEMORY_JEV_API_KEY"):
        monkeypatch.delenv(key, raising=False)
    assert jev_config() is None
    monkeypatch.setenv("PROJECT_MEMORY_JEV_URL", "https://jev.invalid/judge")
    monkeypatch.setenv("PROJECT_MEMORY_JEV_API_KEY", "k")
    monkeypatch.setenv("PROJECT_MEMORY_JEV_MODEL", "jev-1")
    monkeypatch.setenv("PROJECT_MEMORY_JEV_TIMEOUT", "7.5")
    assert jev_config() == {
        "url": "https://jev.invalid/judge",
        "api_key": "k",
        "model": "jev-1",
        "timeout": 7.5,
    }


def test_hub_built_from_config_uses_jev_when_configured(monkeypatch):
    _clear_jev_env(monkeypatch)
    monkeypatch.setenv("PROJECT_MEMORY_JEV_URL", "https://jev.invalid/judge")
    hub = ModelHub(llm=_judge_llm(["a"]))
    assert isinstance(hub.jev_backend, JevBackend)
    assert hub.jev_backend.timeout == float(30)
    assert isinstance(hub.llm_backend, LLMBackend)
    # Every group inherits the default service; one backend is built and shared.
    assert set(hub.jev_backends) == set(judge_module_groups())
    assert len({id(backend) for backend in hub.jev_backends.values()}) == 1


def judge_module_groups():
    return JEV_GROUPS


def test_jev_configs_let_a_group_override_the_default(monkeypatch):
    _clear_jev_env(monkeypatch)
    monkeypatch.setenv("PROJECT_MEMORY_JEV_URL", "https://default.invalid/judge")
    monkeypatch.setenv("PROJECT_MEMORY_JEV_MODEL", "default-model")
    monkeypatch.setenv("PROJECT_MEMORY_JEV_MERGE_DECISION_MODEL", "gate-model")
    monkeypatch.setenv("PROJECT_MEMORY_JEV_TOPIC_URL", "https://topic.invalid/judge")

    configs = jev_configs()
    assert configs["segment"] == {
        "url": "https://default.invalid/judge",
        "api_key": None,
        "model": "default-model",
        "timeout": 30.0,
    }
    assert configs["merge.decision"]["model"] == "gate-model"
    assert configs["merge.decision"]["url"] == "https://default.invalid/judge"
    assert configs["topic"]["url"] == "https://topic.invalid/judge"
    assert configs["topic"]["model"] == "default-model"


def test_a_group_with_options_but_no_url_is_disabled(monkeypatch, caplog):
    _clear_jev_env(monkeypatch)
    monkeypatch.setenv("PROJECT_MEMORY_JEV_TOPIC_MODEL", "topic-model")

    assert "topic" not in jev_configs()
    assert "PROJECT_MEMORY_JEV_TOPIC_*" in caplog.text


def test_no_jev_config_means_no_group_backends(monkeypatch):
    _clear_jev_env(monkeypatch)
    assert jev_configs() == {}
    hub = ModelHub(llm=_judge_llm(["a"]))
    assert hub.jev_backend is None and hub.jev_backends == {}


@pytest.mark.parametrize("default", [True, False])
def test_noul_fallback_is_chosen_by_the_caller(default):
    from memos.project_memory.judge import answered_yes, noul

    assert noul("check") == {"type": "noul", "question": "check"}
    answers = {key: Answer("check", key) for key in (YES, NO, UNSURE)}
    assert answered_yes(answers, YES, default=default)
    assert not answered_yes(answers, NO, default=default)
    assert answered_yes(answers, UNSURE, default=default) is default
    assert answered_yes(answers, "missing", default=default) is default


@pytest.mark.parametrize(
    ("answers", "valid"),
    [
        ({"a": {"choice": "reject"}, "b": {"choice": "unsure"}}, True),
        ({"a": {"choice": "reject"}}, False),
        ({"a": {"choice": ["reject"]}, "b": "reject"}, False),
        ({"a": {"choice": "same_goal", "confidence": "high"}, "b": "reject"}, False),
    ],
)
def test_topic_jev_http_is_one_strict_batch(monkeypatch, answers, valid):
    from unittest.mock import Mock

    from memos.project_memory import judge
    from memos.project_memory.add_algorithm import _choose_topics

    post = Mock()
    post.return_value.json.return_value = {"answers": answers}
    monkeypatch.setattr(judge.requests, "post", post)
    llm = FakeLLM({"attachments": []})
    hub = ModelHub(llm, JevBackend("https://jev.invalid/judge"))
    topics = [{"id": key, "deliverable": "report"} for key in "ab"]
    assert _choose_topics(hub, {}, topics) == []
    post.assert_called_once()
    assert set(post.call_args.kwargs["json"]["questions"]) == {"a", "b"}
    assert len(llm.calls) == int(not valid)


def test_jev_scopes_include_experience_reviews():
    from memos.project_memory.config import JEV_GROUPS
    from memos.project_memory.judge import SCOPE_GROUP

    assert set(SCOPE_GROUP) == {
        "episode.switch",
        "episode.boundary",
        "episode.chatter",
        "episode.assign",
        "dec.select",
        "exp.relevant",
        "exp.gate",
        "episode.gate.experience",
        "episode.quote.semantic.experience",
        "episode.content.witnessed.experience",
        "episode.experience.validation",
    }
    assert set(SCOPE_GROUP.values()) == set(JEV_GROUPS) and len(JEV_GROUPS) == 6


@pytest.mark.parametrize(
    "scope", ["episode.gate.experience", "episode.experience.validation", "exp.gate"]
)
def test_experience_review_uses_llm_when_jev_is_unavailable(scope):
    llm = _judge_llm(["a"])
    hub = ModelHub(llm=llm, jev={})
    answers = hub.judge(scope, {}, {"a": {"type": "noul", "question": "Keep?"}})
    assert answers["a"].is_yes
    assert len(llm.calls) == 1
