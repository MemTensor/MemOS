"""项目记忆的纯规则测试：决策记录的完整性、经验的证据护栏、领域 ID、请求里的内部标志。

接口与存储的测试在 test_relational_routes.py、test_add_*.py 与 tests/project_dbs。
"""

from __future__ import annotations

import pytest

from memos.project_memory import experience as exp
from memos.project_memory.types import (
    EXP_CANDIDATE,
    EXP_VERIFIED,
    Decision,
    ExperienceCard,
    InvariantError,
    Source,
)


# ── 领域 ───────────────────────────────────────────────────────────────────


def _decision() -> Decision:
    return Decision(
        id="d1",
        space_id="s",
        topic_ids=["t"],
        content="A 方案",
        time="2026-10-29T10:00:00+08:00",
        user_ids=["user_b"],
        sources=[Source("c", "m0", "A 方案")],
        user_labels={"user_b": "用户B"},
    )


def test_invariant_current_conclusion_keeps_a_supporter():
    d = _decision()
    d.user_ids = []
    with pytest.raises(InvariantError):
        d.check()


# ── 经验 ───────────────────────────────────────────────────────────────────


def test_experience_steps_preserve_decimal_operands():
    text = "1. Read amount.\n2. Check for nulls.\n3. Use amount / 100.0 as the value."
    assert exp.steps(text) == [
        "Read amount.",
        "Check for nulls.",
        "Use amount / 100.0 as the value.",
    ]


def test_experience_steps_keep_numbered_lists_and_versions():
    assert exp.steps("1、2 秒后重试；2．检查 3.11.7 版本;3. 设置 0．25 秒超时") == [
        "2 秒后重试",
        "检查 3.11.7 版本",
        "设置 0．25 秒超时",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1. Return ratio * 100.", ["Return ratio * 100."]),
        ("1. Return ratio *\n  100.\n2. Check.", ["Return ratio *\n  100.", "Check."]),
        ("1. Return ratio *\n100.", ["Return ratio *\n100."]),
        ("1. Divide by 2.\nCheck for rounding.", ["Divide by 2.\nCheck for rounding."]),
        (
            "Retry on status 503. Keep the original request.",
            ["Retry on status 503. Keep the original request."],
        ),
        ("1. Limit rows to 100.\n2. Use port 8080.", ["Limit rows to 100.", "Use port 8080."]),
        ("1. Divide by 2. 2. Round to 3.", ["Divide by 2.", "Round to 3."]),
        (
            "1. Count rows. 2. Multiply by 100. 3. Check.",
            ["Count rows.", "Multiply by 100.", "Check."],
        ),
        ("1、设置上限 10．；2．重试 3．", ["设置上限 10．", "重试 3．"]),
    ],
)
def test_experience_steps_keep_integers_in_the_action(text, expected):
    assert exp.steps(text) == expected


def test_experience_guard():
    target = ExperienceCard(
        id="k", apply_steps="1. 串行执行", exp_status=EXP_VERIFIED, signal="test"
    )
    weak = ExperienceCard(apply_steps="并行就行", exp_status=EXP_CANDIDATE, signal="none")
    assert exp.guard("refute", weak, target, None)[0] == "add", "没有证据不能推翻"
    assert exp.guard("update", weak, target, {"apply_steps": "并行就行"})[0] == "add"
    strong = ExperienceCard(apply_steps="读之前入队", exp_status=EXP_VERIFIED, signal="test")
    assert exp.guard("refute", strong, target, None)[0] == "add"
    assert exp.guard("update", strong, target, {"apply_steps": "读之前入队"})[0] == "add"
    strong.validation = "入队测试通过"
    assert exp.guard("update", strong, target, {"apply_steps": "读之前入队"})[0] == "update", (
        "有证据的 update 可以改"
    )
    eight = {"apply_steps": "；".join(f"{i}. 步骤{i}" for i in range(1, 9))}
    assert exp.guard("update", strong, target, eight)[0] == "update", "8 步以内可以合并"
    oversized = {"apply_steps": "；".join(f"{i}. 步骤{i}" for i in range(1, 10))}
    assert exp.guard("update", strong, target, oversized)[0] == "add", (
        "合并结果超过 8 步（T2 §5.2 的约束）→ 不写进已有卡片"
    )
    assert exp.guard("confirm", strong, None, None)[0] == "add"


# ── 请求模型 ────────────────────────────────────────────────────────────────


def test_internal_view_flags_cannot_be_forged_and_stay_out_of_schema():
    """内部标志只按视图算：调用方传 true 不起作用；接口字段列表与序列化里都没有。"""
    from memos.api.product_models import APIADDRequest, APISearchRequest

    forged = {"project_view_flag": True, "project_view_only_flag": True}
    r = APIADDRequest.model_validate({"user_id": "u", "messages": [], **forged})
    assert (r.project_view_flag, r.project_view_only_flag) == (False, False)
    r = APIADDRequest.model_validate(
        {"user_id": "u", "messages": [], "allow_memory_view": ["project"], "space_ids": "s"}
    )
    assert (r.project_view_flag, r.project_view_only_flag) == (True, True)
    assert "project_view_flag" not in r.model_dump()
    for model in (APIADDRequest, APISearchRequest):
        props = model.model_json_schema()["properties"]
        assert "project_view_flag" not in props and "project_view_only_flag" not in props
