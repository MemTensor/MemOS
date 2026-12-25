"""Membership, evidence and revision semantics of the S4 Experience writer."""

from copy import deepcopy

import pytest

from memos.project_memory.add_merge import prepare_merge
from tests.project_memory.test_experience_batches import Hub, action, plan_with


def change(key="X", op="update", **fields):
    return {
        **action(key, op),
        "card": {
            "task": "导出超时",
            "problem": "连接超时",
            "apply_steps": "检查连接池",
            "why": None,
            "apply_conditions": None,
            "failed_attempt": None,
            "validation": None,
            **fields,
        },
    }


def prepared(plan, *actions):
    return prepare_merge(Hub(lambda _: list(actions)), plan)


@pytest.mark.parametrize("op", ["update", "confirm", "refute"])
def test_archive_precedes_author_time_and_evidence_changes(op):
    plan = plan_with("X")
    for assign in plan["assignments"]:
        x = assign["topic"]["experiences"][0]
        x.update(user_ids=["alice"], confidence=0.65, time="2026-01-01T00:00:00Z")
        x["card"]["problem"] = "连接超时"
        d = assign["episodes"][0]["drafts"][0]
        d["card"].update(
            validation_witnessed=True, status="verified", signal="test", validation="ok"
        )
    before = deepcopy(x)
    result = prepared(plan, action("X") if op == "confirm" else change(op=op, why="容量不足"))
    row = result["topics"][0]["topic"]["experiences"][0]
    assert row["version"] == (1 if op == "confirm" else 2)
    (revision,) = row["history"]
    assert revision["time"] == before["time"]
    assert revision["user_ids"] == ["alice"]
    assert revision["confidence"] == 0.65
    assert revision["source_count"] == 0
    assert revision["version"] == before["version"]
    assert revision["revision_id"] != row["revision_id"]
    assert row["sources"][-1]["action"] == op
    assert revision["card"]["why"] is None
    assert row["user_ids"] != revision["user_ids"]


def test_confirm_history_is_flat_and_does_not_change_content_version():
    plan = plan_with("X")
    for a in plan["assignments"]:
        ep = a["episodes"][0]
        ep["drafts"].append({**ep["drafts"][0], "draft_id": "next"})
    result = prepared(plan, action("X"))
    row = result["topics"][0]["topic"]["experiences"][0]
    assert [s["source_count"] for s in row["history"]] == [0, 1]
    assert all("history" not in s and "sources" not in s for s in row["history"])
    assert len({row["revision_id"], *(s["revision_id"] for s in row["history"])}) == 3
    assert row["version"] == 1
    assert len(row["sources"]) == 2


@pytest.mark.parametrize("checkpoint", [True, False])
def test_invalid_confirmation_drops_only_that_action_without_implicit_add(checkpoint):
    from contextlib import nullcontext

    from memos.project_memory.entry_checkpoint import checkpoints

    hub = Hub(lambda ids: [action("nonexistent"), action("Y")])
    with checkpoints({}, lambda delta: None) if checkpoint else nullcontext():
        change_set = prepare_merge(hub, plan_with("X", "Y"))
    assert hub.batches == [["X", "Y"]]
    assert change_set["draft_entries"]["draft"]["entries"] == ["Y"]
    assert not any(e["append"]["experiences"] for e in change_set["topics"])


@pytest.mark.parametrize(("limit", "calls"), [(0, 1), (1, 2), (2, 3)])
def test_bad_modify_only_retries_its_target_and_drops_it(monkeypatch, limit, calls):
    from unittest.mock import patch

    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", str(limit))
    hub = Hub(lambda ids: [action("X", "update"), *([action("Y")] if "Y" in ids else [])])
    with patch("memos.project_memory.merge_experience.logger.warning") as warning:
        result = prepare_merge(hub, plan_with("X", "Y"))
    assert warning.call_count == 1
    assert hub.batches == [["X", "Y"]] + [["X"]] * (calls - 1)
    assert result["draft_entries"]["draft"]["entries"] == ["Y"]
    assert not any(e["append"]["experiences"] for e in result["topics"])


def test_corrected_action_keeps_sibling_and_includes_feedback():
    import json

    class RepairHub(Hub):
        def write(self, scope, prompt, inputs, placeholders):
            if self.batches:
                assert "validation_error" in json.loads(placeholders["{{new_card}}"])
            return super().write(scope, prompt, inputs, placeholders)

    hub = RepairHub(
        lambda ids: [action("X", "update"), action("Y")] if "Y" in ids else [change("X")]
    )
    result = prepare_merge(hub, plan_with("X", "Y"))
    assert hub.batches == [["X", "Y"], ["X"]]
    assert result["draft_entries"]["draft"]["entries"] == ["X", "Y"]
    assert [len(r["sources"]) for r in result["topics"][0]["topic"]["experiences"]] == [1, 1]
