"""Independent publications are the replay boundary, including for detached Formation."""

from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.project_memory import entry_publish
from memos.project_memory.entry_conflicts import observe, timed_out


@pytest.fixture
def publication(monkeypatch):
    draft = {"draft_id": "d", "kind": "experience", "retry_entry_ids": ["a", "b"]}
    plan = {"assignments": [{"episodes": [{"id": "ep1", "drafts": [draft]}]}]}
    changes = {
        "space_id": "s",
        "draft_entries": {
            "d": {"kind": "experience", "entries": ["a"], "modifications": {"a": "slot1"}}
        },
    }
    errors = [
        {
            "reason": "version_conflict",
            "entry_type": "experience",
            "entry_ids": ["a"],
            "draft_ids": ["d"],
            "experience_actions": {"a": {"op": "update"}},
        }
    ]
    now = [100]
    ctx = SimpleNamespace(clock=lambda: SimpleNamespace(timestamp=lambda: now[0]))

    @contextmanager
    def progress(*args):
        yield None, plan, None, {}, 0, "k", {}
        if now[0] < 0:
            raise ValueError("fence")

    monkeypatch.setattr(entry_publish, "_progress", progress)
    monkeypatch.setattr(entry_publish, "_write_topics", Mock(return_value=({}, [], errors)))
    return plan, draft, changes, errors, now, ctx


@pytest.mark.parametrize("formation", [False, True])
def test_partial_merge_conflict_clock_is_durable_before_the_final_receipt(publication, formation):
    plan, draft, changes, errors, now, ctx = publication
    for i in range(4):
        now[0] = 100 if i == 0 else 1000
        unresolved = entry_publish._publish(ctx, changes, None, object() if formation else None)
        if i < 3:
            assert unresolved == errors
            assert not draft["committed"]
            assert draft["experience_actions"]["a"]["op"] == "update"
            assert plan["s4_conflicts"]["d"]["ops"]["slot1"]["retries"] == i
        else:
            assert draft["committed"] and not unresolved
            assert timed_out(plan)[0]["episode_id"] == "ep1"


def test_partial_publish_preserves_other_deferred_operations_on_same_draft(publication):
    plan, draft, changes, errors, _, ctx = publication
    errors.clear()
    deferred = [
        {
            "failure": {
                "entry_type": "experience",
                "entry_ids": ["b"],
                "reason": "version_conflict",
                "experience_actions": {"b": {"op": "update"}},
            },
            "drafts": {"d": {"kind": "experience", "entries": ["b"]}},
        }
    ]
    changes["deferred_groups"] = deferred
    assert entry_publish._publish(ctx, changes, None, None) == []
    assert draft["retry_entry_ids"] == ["b"]
    assert not draft["committed"]
    assert draft["committed_entry_ids"] == ["a"]
    assert set(draft["experience_actions"]) == {"b"}


def test_rolled_back_publication_has_no_conflict_event(publication, monkeypatch):
    _, _, changes, _, now, ctx = publication
    events = Mock()
    monkeypatch.setattr(entry_publish, "emit", events)
    now[0] = -1
    with pytest.raises(ValueError, match="fence"):
        entry_publish._publish(ctx, changes, None, None)
    events.assert_not_called()


def test_formation_quota_is_shared_by_the_s4_batch_and_retains_episode_attribution():
    plan = {}
    changes = {
        "draft_entries": {
            key: {
                "kind": "decision",
                "entries": [key],
                "episode_id": owner,
                "modifications": {key: key},
            }
            for key, owner in [("a", "ep1"), ("b", "ep2")]
        }
    }
    (event,) = observe(plan, changes, [{"entry_ids": ["a"], "reason": "version_conflict"}], 0)
    assert event["quota"] == 6 and event["episode_id"] == "ep1"


def test_measure_write_gate_without_reporting_an_entry_conflict(monkeypatch):
    from memos.project_memory import entry_conflicts

    log = Mock()
    monkeypatch.setattr(entry_conflicts, "logger", log)
    monkeypatch.setattr(entry_conflicts, "perf_counter", Mock(side_effect=[10.0, 10.025]))
    read = Mock(return_value={"commit_clock": 0})
    cur = object()
    monkeypatch.setattr(entry_conflicts, "read_space", read)
    assert entry_conflicts.lock_space(cur, "s", "episode", "publish") == read.return_value
    read.assert_called_once_with(cur, "s", lock=True, shared=False)
    assert log.info.call_args.args[1:] == ("s", "episode", "publish", 25)
    log.warning.assert_not_called()


def test_publishing_other_lane_cannot_replace_a_waiting_drafts_retry_targets(publication):
    plan, draft, changes, errors, _, ctx = publication
    errors.clear()
    plan["assignments"][0]["episodes"][0]["drafts"].append({"draft_id": "t", "kind": "timeline"})
    changes["draft_entries"] = {"t": {"kind": "timeline", "entries": ["tick"]}}
    changes["deferred_groups"] = [
        {
            "failure": {
                "entry_ids": ["b"],
                "reason": "version_conflict",
                "entry_type": "experience",
            },
            "drafts": {"d": {"kind": "experience", "entries": ["b"]}},
        }
    ]
    entry_publish._publish(ctx, changes, None, None)
    assert draft["retry_entry_ids"] == ["a", "b"]
