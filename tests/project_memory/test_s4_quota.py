"""Exercise the S4 write boundary across durable round trips and independent failures."""

from unittest.mock import Mock

import pytest

from memos.project_dbs.item import AddStage, JsonPart
from memos.project_memory.add_queue.steps import entries
from memos.project_memory.add_queue.steps.common import AddResult
from memos.project_memory.config import S4Settings
from tests.project_memory.test_add_entry_retry import _job, _step


def test_config_validation(monkeypatch):
    prefix = "PROJECT_MEMORY_ADD_S4_"
    monkeypatch.setenv(prefix + "WARN_RETRY_RATIO", "3.5")
    assert S4Settings.from_env().warn_retry_ratio == 3.5
    for key, value in [
        ("MAX_RETRIES", "0"),
        ("CONFLICT_TIMEOUT_SECONDS", "0"),
        ("WARN_RETRY_RATIO", "nan"),
        ("QUEUE_SIZE", "-1"),
        ("WAIT_MIN_SECONDS", "7"),
    ]:
        with monkeypatch.context() as m:
            m.setenv(prefix + key, value)
            with pytest.raises(ValueError):
                S4Settings.from_env()


def _write(monkeypatch, data, failed, *, targets=("a",), reason="version_conflict", deferred=False):
    step = _step(entries.EntryStep)
    changes = {
        "space_id": "s",
        "episode_id": "episode",
        "draft_entries": {
            "d": {
                "kind": "experience",
                "entries": list(targets),
                "modifications": {key: key for key in targets},
            }
        },
    }
    receipt = {
        "topic_ids": ["topic"],
        "entries_failed": [
            {"entry_ids": [key], "reason": reason, "deferred": deferred} for key in failed
        ],
    }
    monkeypatch.setattr(entries, "commit_changeset", Mock(return_value=receipt))
    job = _job(attempt=9, space_id="s", organize_result=JsonPart.model_validate(data))
    cur = Mock()
    result = AddResult(target=AddStage.DONE, data={"changeset": changes})
    step.write(cur, None, job, result)
    if result.target == AddStage.ORGANIZE_ENTRIES:
        return result, cur.execute.call_args.args[1][1].adapted
    return result, None


def _initial():
    return {"topic_plan": {"staging_episode": {"drafts": [{"draft_id": "d"}]}}}


def test_db_attempts_queue_wakeups_and_model_failures_do_not_shorten_the_clock(monkeypatch):
    data = _initial()
    for _ in range(13):
        result, data = _write(monkeypatch, data, ["a"])
        assert not result.error
    result, data = _write(monkeypatch, data, ["a"], deferred=True)
    assert not result.error and data["retry"]["reason"] == "HOT_QUEUE_WAIT"
    result, data = _write(monkeypatch, data, ["a"], reason="model_call_failed")
    assert not result.error
    op = data["topic_plan"]["s4_conflicts"]["d"]["ops"]["a"]
    assert op["retries"] == 12
    op["first_conflict_at"] -= 7200
    result, _ = _write(monkeypatch, data, ["a"])
    assert result.error["reason"] == "VERSION_CONFLICT_RETRY_EXHAUSTED"
    assert result.error["attempt"] == 14
    assert result.error["partial_result"]["topic_ids"] == ["topic"]


def test_timing_out_one_operation_does_not_cancel_or_replay_siblings(monkeypatch):
    result, data = _write(monkeypatch, _initial(), "ab", targets="abc")
    data["topic_plan"]["s4_conflicts"]["d"]["ops"]["a"]["first_conflict_at"] -= 7200
    for _ in range(3):
        result, data = _write(monkeypatch, data, "ab", targets="ab")
        assert not result.error
    assert data["topic_plan"]["staging_episode"]["drafts"][0]["retry_entry_ids"] == ["b"]
    assert [f["entry_ids"] for f in data["entries_failed"]] == [["b"]]
    result, _ = _write(monkeypatch, data, [], targets="b")
    assert result.error["reason"] == "VERSION_CONFLICT_RETRY_EXHAUSTED"
    receipt = result.error["partial_result"]["commit_receipt"]
    assert receipt["committed"] == {"d": ["b", "c"]}
    assert [op["operation_id"] for op in receipt["timed_out"]] == ["a"]


def test_nonconflict_failures_still_have_their_own_limit(monkeypatch):
    data = _initial()
    for _ in range(3):
        result, data = _write(monkeypatch, data, "a", reason="model_call_failed")
        assert not result.error
    result, _ = _write(monkeypatch, data, "a", reason="model_call_failed")
    assert result.error["reason"] == "MODEL_CALL_FAILED"
    assert result.error["attempt"] == 4
