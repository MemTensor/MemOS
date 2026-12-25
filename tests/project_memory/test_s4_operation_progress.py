"""Per-operation receipts must survive retries and Formation replays."""

import pytest

from memos.project_memory.entry_progress import _failed_drafts, advance_plan


@pytest.mark.parametrize("key", ["draft_ids", "deferred_drafts"])
def test_same_entry_two_drafts_only_one_conflicted(key):
    changes = {
        "draft_entries": {d: {"kind": "experience", "entries": ["x", "y"]} for d in ("a", "b")}
    }
    failures = [
        {"entry_ids": ["x"], key: ["a"], "reason": "version_conflict"},
        {"entry_ids": ["y"], key: ["b"], "reason": "model_call_failed"},
    ]
    a, b = _failed_drafts(changes, failures)
    assert a["reason"] == "version_conflict"
    assert b["reason"] == "model_call_failed"
    drafts = [{"draft_id": d} for d in ("a", "b")]
    advance_plan({"staging_episode": {"drafts": drafts}}, changes, failures)
    assert drafts[0]["committed_entry_ids"] == ["y"]
    assert drafts[1]["retry_entry_ids"] == ["y"]
    assert _failed_drafts(changes, failures[:1]) == [a]


@pytest.mark.parametrize(
    "field,payload",
    [
        ("decision_edit", {"key": "x", "source": "old"}),
        ("experience_actions", {"x": {"action": "update"}}),
    ],
)
def test_partial_retains_matching_edit_only(field, payload):
    items = {
        "a": {"kind": "decision", "entries": ["x"]},
        "b": {"kind": "decision", "entries": ["x"]},
    }
    failures = [{"entry_ids": ["x"], "draft_ids": ["a"], field: payload}]
    a, b = {"draft_id": "a"}, {"draft_id": "b"}
    plan = {"assignments": [{"topic": {"id": "t"}, "episodes": [{"drafts": [a, b]}]}]}
    advance_plan(plan, {"draft_entries": items}, failures)
    assert a[field] == payload and not a["committed"]
    assert b["committed"] and field not in b


def test_legacy_failure_without_draft_identity():
    changes = {"draft_entries": {"d": {"entries": ["x"]}}}
    assert _failed_drafts(changes, [{"entry_ids": ["x"]}]) == [
        {"draft_id": "d", "kind": "entry", "reason": "entry_failed"}
    ]
