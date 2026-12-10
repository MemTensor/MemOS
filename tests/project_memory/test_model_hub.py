import json

import pytest

from memos.project_memory.config import jev_config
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


def test_llm_only_hub_answers_every_question_with_the_judge_prompt():
    llm = _judge_llm(["a", "b"])
    hub = ModelHub(llm=llm)
    out = hub.judge("q", {"x": 1}, {"a": {"type": "noul"}, "b": {"type": "noul"}})
    assert {k: v.value for k, v in out.items()} == {"a": YES, "b": YES}
    # One call, through the LLM judge protocol.
    assert len(llm.calls) == 1


def test_write_always_goes_to_the_llm_even_with_jev():
    llm = FakeLLM({"ok": True})
    jev = FakeJev()
    hub = ModelHub(llm=llm, jev=jev)
    assert hub.write("episode.extract", "prompt", {}) == {"ok": True}
    assert jev.calls == []


def test_jev_routed_questions_go_to_jev_and_others_to_the_llm():
    llm = _judge_llm(["b"])
    jev = FakeJev({"a": YES})
    hub = ModelHub(llm=llm, jev=jev)
    questions = {
        "a": {"type": "noul", "route": "jev"},
        "b": {"type": "noul", "route": "llm"},
    }
    out = hub.judge("q", {}, questions)
    assert out["a"].value == YES and out["b"].value == YES
    assert [set(c[2]) for c in jev.calls] == [{"a"}]
    assert len(llm.calls) == 1
    # The routing hint is not sent to the backend.
    assert "route" not in jev.calls[0][2]["a"]


def test_llm_routed_questions_never_reach_jev():
    llm = _judge_llm(["a"])
    jev = FakeJev({"a": NO})
    hub = ModelHub(llm=llm, jev=jev)
    out = hub.judge("q", {}, {"a": {"type": "noul", "route": "llm"}})
    assert out["a"].value == YES
    assert jev.calls == []


def test_jev_failure_falls_back_to_the_llm_judge():
    llm = _judge_llm(["a"])
    jev = FakeJev(error=ModelError("jev is down"))
    hub = ModelHub(llm=llm, jev=jev)
    out = hub.judge("q", {}, {"a": {"type": "noul", "route": "jev"}})
    assert out["a"].value == YES
    assert len(jev.calls) == 1 and len(llm.calls) == 1


def test_jev_only_hub_fails_a_jev_question_without_an_llm():
    hub = ModelHub(llm=None, jev=FakeJev(error=ModelError("down")))
    with pytest.raises(ModelError):
        hub.judge("q", {}, {"a": {"type": "noul", "route": "jev"}})


def test_default_route_is_the_llm():
    llm = _judge_llm(["a"])
    jev = FakeJev({"a": NO})
    hub = ModelHub(llm=llm, jev=jev)
    assert hub.judge("q", {}, {"a": {"type": "noul"}})["a"].value == YES
    assert jev.calls == []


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
                        "选": {"choice": "b"},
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
        "坏": {"type": "choice", "criteria": {"a": {}, "b": {}}},
    }
    out = backend.answer("dec.same_object", {"s": 1}, questions)
    assert {k: v.value for k, v in out.items()} == {
        "高": YES,
        "低": NO,
        "中": UNSURE,
        "选": "b",
        "坏": "",
    }
    [(url, body, headers, timeout)] = recorded
    assert url == "https://jev.invalid/judge"
    assert body["model"] == "jev-1" and body["scope"] == "dec.same_object"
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
    monkeypatch.setenv("PROJECT_MEMORY_JEV_URL", "https://jev.invalid/judge")
    monkeypatch.delenv("PROJECT_MEMORY_JEV_API_KEY", raising=False)
    monkeypatch.delenv("PROJECT_MEMORY_JEV_MODEL", raising=False)
    monkeypatch.delenv("PROJECT_MEMORY_JEV_TIMEOUT", raising=False)
    hub = ModelHub(llm=_judge_llm(["a"]))
    assert isinstance(hub.jev_backend, JevBackend)
    assert hub.jev_backend.timeout == float(30)
    assert isinstance(hub.llm_backend, LLMBackend)
