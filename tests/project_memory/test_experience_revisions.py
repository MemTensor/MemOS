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
