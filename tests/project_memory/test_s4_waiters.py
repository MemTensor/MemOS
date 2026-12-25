"""S4 schedules independent edits even when one target is hot."""

from unittest.mock import Mock

import pytest

from memos.project_memory import entry_hot as hot
from memos.project_memory.entry_progress import advance_plan


def failure(key="a", action="update", **kw):
    return {
        "entry_ids": [key],
        "draft_ids": ["d"],
        "reason": "version_conflict",
        "entry_type": "experience",
        "write_type": action,
        "roots": [key],
        "experience_actions": {key: {"action": action}},
        **kw,
    }


def changes():
    return {
        "draft_entries": {
            k: {
                "kind": "experience",
                "episode_id": "ep",
                "entries": ["a", "b"],
                "modifications": {"a": k + "1", "b": k + "2"},
            }
            for k in ("d", "other")
        }
    }


@pytest.mark.parametrize(
    "action",
    ["create", "active", "add", "overwrite", "join", "confirm", "reject", "conflict", "archive"],
)
def test_only_modifying_actions_join_queue(action):
    assert not hot.targets([failure(action=action)])
    assert not hot.registration(changes(), [failure(action=action)], 15)["groups"]


@pytest.mark.parametrize("action", ["modify", "update", "refute", "", None])
def test_distinct_edit_waiter_has_exact_target_and_owner(action):
    state = hot.registration(changes(), [failure(action=action)], 15)
    assert state["keys"] == ["experience:a"]
    assert list(state["groups"][0]["drafts"]) == ["d"]
    assert state["groups"][0]["drafts"]["d"]["modifications"] == {"a": "d1"}


@pytest.mark.parametrize("reason", ["entry_not_in_topic", "model_call_failed", "snapshot_changed"])
def test_non_version_issues_have_no_hot_target(reason):
    assert not hot.targets([failure(reason=reason)])


def test_waiter_does_not_swallow_second_operation_on_same_draft():
    draft = {
        "draft_id": "d",
        "retry_entry_ids": ["a", "b"],
        "required_entry_ids": ["b"],
        "experience_actions": {"a": {"action": "update"}, "b": {"action": "update"}},
    }
    plan = {"staging_episode": {"drafts": [draft]}}
    state = hot.registration(changes(), [failure(), failure("b")], 20)
    waiting = hot.defer_groups(plan, state, {"experience:a"})
    assert len(waiting) == 1
    assert not draft.get("committed")
    assert draft["retry_entry_ids"] == ["b"] and draft["required_entry_ids"] == ["b"]
    assert list(draft["experience_actions"]) == ["b"]
    written = {
        "draft_entries": {
            "d": {"kind": "experience", "entries": ["b"], "modifications": {"b": "d2"}}
        }
    }
    hot.carry_deferred(written, waiting)
    assert written["draft_entries"]["d"]["modifications"] == {"a": "d1", "b": "d2"}
    advance_plan(plan, written, written["deferred_failures"])
    assert draft["retry_entry_ids"] == ["a"]
    assert draft["committed_entry_ids"] == ["b"]
    assert list(draft["experience_actions"]) == ["a"]


def test_fixed_and_latest_are_routed_independently(monkeypatch):
    a = failure("a", "modify", entry_type="decision", target_mode="latest", roots=["old"])
    b = failure("b", "modify", entry_type="decision", target_mode="fixed", roots=["old"])
    state = hot.registration(changes(), [a, b], 15)
    monkeypatch.setattr(hot, "lineage", lambda *args: {})
    monkeypatch.setattr(
        hot, "follow_target", lambda chain, key, f: "new" if f["target_mode"] == "latest" else key
    )
    cur = Mock()
    cur.fetchall.return_value = [{"episode_id": "job", "hot": state, "token": None}]
    assert hot.reserved(cur, "s", "other", []) == {"decision:new", "decision:old"}
    assert hot.reserved(cur, "s", "other", ["decision:old"]) == {"decision:new"}


def test_overwrite_receipts_from_old_workers_never_block_modify():
    cur = Mock()
    cur.fetchall.return_value = [
        {
            "episode_id": "job",
            "token": None,
            "hot": {
                "keys": ["decision:x"],
                "groups": [
                    {
                        "failure": failure("x", entry_type="decision", overwrite={"source": "x"}),
                        "drafts": {},
                    }
                ],
            },
        }
    ]
    assert not hot.reserved(cur, "space", "other", [])
