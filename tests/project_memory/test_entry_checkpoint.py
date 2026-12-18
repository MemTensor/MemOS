from unittest.mock import Mock

import pytest

from memos.project_memory.decision_status import judge_batch
from memos.project_memory.entry_checkpoint import checkpoints, memo
from memos.project_memory.judge import ModelError
from tests.project_memory.test_decision_status import change, event


def test_restart_reuses_validated_batch_without_prompt_or_raw_response():
    kept = {}
    hub = Mock()
    calls = []

    def write(scope, prompt, inputs):
        news = inputs["new_decisions"]
        calls.append(len(news))
        if len(calls) == 2:
            raise ModelError("bad JSON")
        return {"actions": [change(r["id"], "active") for r in news]}

    hub.write.side_effect = write
    news = [event(str(n), n) for n in range(1, 20)]
    news[0]["quote"] = "secret"
    with checkpoints({}, kept.update), pytest.raises(ModelError):
        judge_batch(hub, [], news)
    assert kept and "pool" not in str(kept) and "secret" not in str(kept)
    with checkpoints(kept, kept.update):
        updates = judge_batch(hub, [], news)
    assert len(updates) == 19
    assert sum(calls) - calls[1] == 19


def test_cache_rejects_new_dependencies():
    kept = {}
    compute = Mock(return_value=[1])
    with checkpoints({}, kept.update):
        memo("exp", {"version": 1}, compute)
    with checkpoints(kept, kept.update):
        memo("exp", {"version": 1}, compute)
        memo("exp", {"version": 2}, compute)
    assert compute.call_count == 2


def test_model_failure_keeps_unrelated_timeline_and_only_retries_decision(monkeypatch):
    from memos.project_memory import add_merge
    from memos.project_memory.entry_progress import advance_plan

    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "all")
    monkeypatch.setattr(add_merge, "plan_status", Mock(side_effect=ModelError("truncated")))
    decision = {"draft_id": "rule", "kind": "decision", "authors": ["member"], "content": "pool"}
    timeline = {
        "draft_id": "progress",
        "kind": "timeline",
        "authors": ["member"],
        "content": "deployed",
        "chat_time": "2026-12-16T01:00:00Z",
        "quote": "deployed",
        "source_refs": [{"message_id": "m"}],
    }
    episode = {"space_id": "s", "id": "e", "drafts": [decision, timeline]}
    plan = {
        "space_id": "s",
        "episode_id": "e",
        "staging": {"reason": "test"},
        "formation": None,
        "assignments": [],
        "staged_updates": [],
        "warnings": [],
        "staging_episode": episode,
    }

    def append(topic, ep, draft, touched, **kwargs):
        touched.add("event")

    monkeypatch.setattr(add_merge, "prepare_timeline", append)
    with checkpoints({}, Mock()):
        changes = add_merge.prepare_merge(Mock(), plan)
    assert changes["draft_entries"]["progress"]["entries"] == ["event"]
    advance_plan(plan, changes, changes["model_failures"])
    assert timeline["committed"] and not decision["committed"]
    assert "retry_entry_ids" not in decision


def test_budget_rejects_truncated_status_and_passes_timeout(monkeypatch, caplog):
    from memos.project_memory.entry_budget import guarded
    from memos.project_memory.judge import LLMBackend

    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "false")
    llm = Mock()
    llm.generate.return_value = '{"incomplete":{"updates":[]}, "unclosed":'
    backend = LLMBackend(llm)
    with pytest.raises(ModelError):
        guarded(lambda: backend._call("dec.status", "system", "user"), lambda: None, 120)
    llm.generate.assert_called_once()
    assert 0 < llm.generate.call_args.kwargs["timeout"] <= 1200
    assert "unclosed" not in caplog.text
