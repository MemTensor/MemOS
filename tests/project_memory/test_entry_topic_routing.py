"""Multi-Topic Episodes must not broadcast individual decisions or experience cards."""

from copy import deepcopy

import pytest

from memos.project_memory.add_merge import attach_metadata, prepare_merge
from tests.project_memory.test_add_metadata import Writer
from tests.project_memory.test_timeline_routing import _plan


def _mixed():
    plan = _plan("导出已上线", "搜索只允许中文", "超时后改用分批读取")
    for group in plan["assignments"]:
        _, rule, lesson = group["episodes"][0]["drafts"]
        rule.update(kind="decision")
        lesson.update(
            kind="experience",
            quote="导出超时后改用分批读取",
            card={
                "task": "导出订单",
                "problem": "超时",
                "apply_steps": "分批读取",
                "apply_conditions": "大批量",
            },
        )
    return plan


def _reply(*matches):
    return {"summary": "优化服务", "description": "正在开发。", "entry_matches": list(matches)}


def match(n, score, obj=""):
    return {"n": n, "confidence": score, "joint_object": obj}


def test_route_before_legacy_decision_and_experience_merge(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "legacy")
    plan = _mixed()
    snapshot = deepcopy(plan)
    writer = Writer(
        dict(_reply(match(2, 0.1), match(1, 0.95)), timeline_matches=[match(1, 0.2)]),
        dict(_reply(match(1, 0.2), match(2, 0.97)), timeline_matches=[match(1, 0.9)]),
    )
    routed = attach_metadata(writer, plan)
    changes = prepare_merge(None, routed)
    search, export = [edit["append"] for edit in changes["topics"]]
    assert len(search["decisions"]) == 1 and not export["decisions"]
    assert not search["experiences"] and export["experiences"][0]["topic_ids"] == ["export"]
    assert not search["timeline"] and len(export["timeline"]) == 1
    assert plan == snapshot and len(writer.inputs) == 2
    assert routed["entry_routes"] == {"d2": ["search"], "d3": ["export"]}
    assert routed["timeline_routes"] == {"d1": ["export"]}
    assert [r["kind"] for r in writer.inputs[0]["pending_entries"]] == ["decision", "experience"]
    assert "导出订单" in str(writer.inputs[0]["pending_entries"][1])
    assert "适用" in writer.prompts[0] and "同一规则" in writer.prompts[0]
    assert changes["linked_topic_ids"] == ["search", "export"]


@pytest.mark.parametrize("kind", ["decision", "experience"])
@pytest.mark.parametrize(
    ("score", "obj", "shared"),
    [
        (0.90, "搜索", True),
        (0.89, "搜索", False),
        (0.99, "", False),
        (1.0, "导出", False),
        (True, "搜索", False),
        ("high", "搜索", False),
    ],
)
def test_joint_entries_need_two_independent_direct_witnesses(kind, score, obj, shared):
    plan = _plan("导出与搜索统一按租户隔离")
    for group in plan["assignments"]:
        group["episodes"][0]["drafts"][0]["kind"] = kind
    writer = Writer(_reply(match(1, score, obj)), _reply(match(1, 1.0, "导出")))
    routed = attach_metadata(writer, plan)
    assert set(routed["entry_routes"]["d1"]) == ({"search", "export"} if shared else {"export"})
    assert len(writer.inputs) == 2 and "pending_timeline" not in writer.inputs[0]


def test_conservative_fallback_uses_card_scope_and_stays_frozen():
    plan = _mixed()
    writer = Writer(_reply(), _reply())
    routed = attach_metadata(writer, plan)
    assert routed["entry_routes"] == {"d2": ["search"], "d3": ["export"]}
    routed["assignments"][0]["topic"]["topic_summary"] = "导出订单"
    writer.answers.append(_reply(match(1, 1.0)))
    refreshed = attach_metadata(writer, routed)
    assert "pending_entries" not in writer.inputs[-1]
    assert writer.inputs[-1]["evidence"]["drafts"] == ["搜索只允许中文"]
    assert refreshed["entry_routes"] == routed["entry_routes"]


def test_disabled_kinds_do_not_get_scored(monkeypatch):
    from memos.project_memory import config

    monkeypatch.setattr(config, "ENTRY_TYPES", frozenset({"decision"}))
    writer = Writer(_reply(match(1, 0.9)), _reply(match(1, 0.1)))
    out = attach_metadata(writer, _mixed())
    assert out["entry_routes"] == {"d2": ["search"]}
    assert [r["kind"] for r in writer.inputs[0]["pending_entries"]] == ["decision"]
    assert "pending_timeline" not in writer.inputs[0]
