"""项目记忆的纯规则测试：决策的护栏与状态转移、经验的证据护栏、领域 ID、请求里的内部标志。

接口与存储的测试在 test_relational_routes.py、test_add_*.py 与 tests/project_dbs。
"""

from __future__ import annotations

import pytest

from memos.project_memory import decision as dec
from memos.project_memory import experience as exp
from memos.project_memory.judge import Answer, ModelError
from memos.project_memory.types import (
    EXP_CANDIDATE,
    EXP_VERIFIED,
    Decision,
    DecisionDraft,
    ExperienceCard,
    InvariantError,
    Source,
)
from tests.project_memory.helpers import model_hub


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


def _draft(content="B 方案", message="m1", time="2026-10-30T10:00:00+08:00", **extra):
    return DecisionDraft(message, "q", content, user_id="user_b", name="用户B", time=time, **extra)


class Judge:
    """Answers every yes/no question with one value (or raises, for the failure path)."""

    def __init__(self, value="yes", error=None):
        self.value = value
        self.error = error

    def __call__(self, scope, state, questions):
        if self.error is not None:
            raise self.error
        return {key: Answer(key, self.value, "") for key in questions}


@pytest.mark.parametrize(
    ("row", "action", "target"),
    [
        ({"decision_id": None}, "add", None),
        ({"decision_id": "d1", "same_as": "current"}, "join", "d1"),
        # The author is the only supporter: a later different value revises their own rule.
        ({"decision_id": "d1"}, "rewrite", "d1"),
        ({"decision_id": "d1", "action": "revise"}, "rewrite", "d1"),  # old vocabulary is ignored
        ({"decision_id": "d9"}, "add", None),  # not recalled
    ],
)
def test_decide_turns_the_comparison_into_an_action(row, action, target):
    plan = dec.decide(_draft(), row, {"d1": _decision()})
    assert (plan.action, plan.decision_id) == (action, target)


def test_a_later_statement_that_asks_for_a_change_rewrites_the_conclusion():
    plan = dec.decide(_draft(), {"decision_id": "d1"}, {"d1": _decision()}, judge=Judge("yes"))
    assert plan.action == dec.OP_REWRITE


def test_a_later_statement_that_only_offers_another_option_stays_a_conflict():
    # Someone else supports the conclusion, so the author's alternative is a real disagreement.
    d = _decision()
    d.user_ids = ["user_b", "user_c"]
    plan = dec.decide(_draft(), {"decision_id": "d1"}, {"d1": d}, judge=Judge("no"))
    assert plan.action == dec.OP_CONFLICT


def test_a_sole_supporter_stating_a_different_value_rewrites_their_own_rule():
    plan = dec.decide(_draft(), {"decision_id": "d1"}, {"d1": _decision()}, judge=Judge("no"))
    assert plan.action == dec.OP_REWRITE
    assert "只有这一位成员支持" in plan.guarded[-1]


def test_an_unreadable_change_judgment_keeps_the_statement_as_a_conflict():
    d = _decision()
    d.user_ids = ["user_b", "user_c"]
    plan = dec.decide(
        _draft(), {"decision_id": "d1"}, {"d1": d}, judge=Judge(error=ModelError("x"))
    )
    assert plan.action == dec.OP_CONFLICT


def test_another_users_different_conclusion_is_kept_as_a_conflict():
    d = _decision()
    other = DecisionDraft("m2", "改成 B", "B 方案", user_id="user_c", name="用户C",
                          time="2026-10-30T10:00:00+08:00", change_reason="A 方案太慢")  # fmt: skip
    plan = dec.decide(other, {"decision_id": "d1"}, {"d1": d})
    assert plan.action == "conflict"
    after, _ = dec.apply(d, plan, other, "conv")
    assert (after.content, after.user_ids, after.history) == ("A 方案", ["user_b"], [])
    (conflict,) = after.conflicts
    assert (conflict.content, conflict.user_ids, conflict.sources[0].message_id) == (
        "B 方案", ["user_c"], "m2"
    )  # fmt: skip
    assert after.version == d.version + 1 and d.content == "A 方案", "输入不变"


def test_reaffirm_keeps_the_conclusion_and_takes_the_later_time():
    d = _decision()
    later_draft = _draft("A 方案", time="2026-10-31T10:00:00+08:00")
    after, _ = dec.apply(d, dec.Plan(action=dec.OP_JOIN, decision_id="d1"), later_draft, "c")
    assert (after.content, after.history) == ("A 方案", [])
    assert after.time == "2026-10-31T10:00:00+08:00"
    earlier, _ = dec.apply(
        d, dec.Plan(action=dec.OP_JOIN), _draft("A 方案", time="2026-10-01"), "c"
    )
    assert earlier.time == d.time, "重申不把时间往回拨"
    newcomer = DecisionDraft("m5", "q", "A 方案", user_id="user_c", name="用户C", time="")
    joined, _ = dec.apply(d, dec.Plan(action=dec.OP_JOIN), newcomer, "c")
    assert joined.user_ids == ["user_b", "user_c"]


def test_an_earlier_statement_goes_to_history_even_when_it_asks_for_a_change():
    old = _draft(time="2026-10-28T10:00:00+08:00", change_reason="A 方案太慢")
    plan = dec.decide(old, {"decision_id": "d1"}, {"d1": _decision()}, judge=Judge("yes"))
    assert plan.action == dec.OP_ARCHIVE
    after, _ = dec.apply(_decision(), plan, old, "conv")
    assert after.content == "A 方案" and after.user_ids == ["user_b"]
    (archived,) = after.history
    assert (archived.content, archived.user_ids) == ("B 方案", ["user_b"])


def test_revising_to_the_same_text_is_a_join():
    same = _draft("A  方案")
    plan = dec.decide(same, {"decision_id": "d1"}, {"d1": _decision()})
    assert (plan.action, plan.same_as) == ("join", "current") and plan.guarded


def test_join_preserves_the_submitters_of_each_quote():
    target = _decision()
    target.sources[0].user_ids = ["first-submitter"]
    draft = DecisionDraft(
        "m-new",
        "同意 A 方案",
        target.content,
        user_id="new-speaker",
        submitter_ids=["submitter-1", "submitter-2"],
        episode_id="new-episode",
    )
    updated, _ = dec.apply(target, dec.Plan(action=dec.OP_JOIN, same_as="current"), draft, "c")
    assert [s.user_ids for s in updated.sources] == [
        ["first-submitter"],
        ["submitter-1", "submitter-2"],
    ]
    assert [s.message_id for s in updated.sources] == ["m0", "m-new"]
    assert updated.sources[-1].episode_id == "new-episode"
    assert "new-speaker" in updated.user_ids


def test_complete_decision_update_requires_a_recalled_decision_and_item():
    target = _decision()
    hub = model_hub()

    def answer(**row):
        hub.write.return_value = {"results": [{"n": 1, **row}]}
        return dec.update(hub, [_draft()], [target], "Topic", require_complete=True)

    assert answer(decision_id=None)[0]["decision_id"] is None
    assert answer(decision_id="d1")[0]["decision_id"] == "d1"
    assert answer(decision_id="d1", same_as="current")[0]["same_as"] == "current"
    # An action from the older contract is ignored rather than rejected.
    assert answer(decision_id="d1", action="revise")[0]["decision_id"] == "d1"
    for bad in (
        {"decision_id": "d9"},
        {"decision_id": "d1", "same_as": "c9"},
        {"n": 2, "decision_id": None},
    ):
        with pytest.raises(ModelError, match="Decision update"):
            answer(**bad)


def test_decision_update_prompt_only_compares():
    for word in ("same_as", "adopts", "decision_id", "history"):
        assert word in dec.DECISION_UPDATE
    assert "不同用户" in dec.DECISION_UPDATE and "同一位用户" in dec.DECISION_UPDATE
    for word in ("负责人", "拍板", "action", "approved_by", "resolve", "rewrite"):
        assert word not in dec.DECISION_UPDATE


def test_invariant_current_conclusion_keeps_a_supporter():
    d = _decision()
    d.user_ids = []
    with pytest.raises(InvariantError):
        d.check()


def test_sibling_rules_from_one_message_never_revise_each_other():
    d = _decision()
    d.sources = [Source("conv", "m-sample", "留样 125 克，保存 48 小时。")]
    sibling = _draft("每道菜留样 125 克。", message="m-sample")
    row = {"decision_id": "d1"}
    plan = dec.decide(sibling, row, {"d1": d}, judge=Judge("yes"))
    assert plan.action == "add" and plan.decision_id is None and plan.guarded
    later = _draft("每道菜留样 150 克。", "m-later")
    assert dec.decide(later, row, {"d1": d}, judge=Judge("yes")).action == "rewrite"


# ── 经验 ───────────────────────────────────────────────────────────────────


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
