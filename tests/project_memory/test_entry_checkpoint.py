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
        return {"updates": [change(r["id"], 0) for r in news], "raw": "secret"}

    hub.write.side_effect = write
    news = [event(str(n), n) for n in range(1, 20)]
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
