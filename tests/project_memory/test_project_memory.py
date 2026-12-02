"""项目记忆的纯规则测试：决策的护栏与状态转移、经验的证据护栏、领域 ID、请求里的内部标志。

接口与存储的测试在 test_relational_routes.py、test_add_*.py 与 tests/project_dbs。
"""

from __future__ import annotations

from unittest.mock import Mock

import pytest

from memos.project_memory import decision as dec
from memos.project_memory import experience as exp
from memos.project_memory.judge import ModelError
from memos.project_memory.types import (
    EXP_CANDIDATE,
    EXP_VERIFIED,
    Decision,
    DecisionDraft,
    ExperienceCard,
    InvariantError,
    Source,
)


# ── 领域 ───────────────────────────────────────────────────────────────────


def test_domains_stored_without_an_id_get_a_stable_one():
    """加 domain_id 之前写入的领域：每次读到同一个 ID，写回后保存下来，改名也不变。"""
    from memos.project_memory.types import Space

    stored = {
        "space_id": "space-1",
        "space_name": "S",
        "domains": [{"name": "代码开发", "description": "d"}, {"name": "产品设计"}],
    }
    first, again = Space.from_props(stored), Space.from_props(stored)
    ids = [d.domain_id for d in first.domains]
    assert all(ids) and len(set(ids)) == 2 and ids == [d.domain_id for d in again.domains]
    assert Space.from_props({**stored, "space_id": "space-2"}).domains[0].domain_id != ids[0]

    first.domains[0].name = "工程开发"
    saved = first.to_props()
    assert saved["domains"][0] == {"name": "工程开发", "description": "d", "domain_id": ids[0]}
    assert [d.domain_id for d in Space.from_props(saved).domains] == ids
    assert first.to_api()["domains"][1] == {
        "domain_id": ids[1],
        "name": "产品设计",
        "description": "",
    }


# ── 决策 ───────────────────────────────────────────────────────────────────


def _decision() -> Decision:
    return Decision(
        id="d1",
        space_id="s",
        topic_id="t",
        content="A 方案",
        time="2026-10-29T10:00:00+08:00",
        user_ids=["user_b"],
        source=Source("c", "m0", "A 方案"),
        user_labels={"user_b": "用户B"},
    )


def test_decide_owner_rewrites_non_owner_conflicts_old_message_cannot_rewrite():
    d = _decision()
    owner = DecisionDraft(
        "m1", "q", "B 方案", user_id="user_b", name="用户B", time="2026-10-30T10:00:00+08:00"
    )
    other = DecisionDraft(
        "m2", "q", "B 方案", user_id="user_c", name="用户C", time="2026-10-30T10:00:00+08:00"
    )
    old = DecisionDraft(
        "m3", "q", "B 方案", user_id="user_b", name="用户B", time="2026-10-28T10:00:00+08:00"
    )
    row = {"decision_id": "d1", "same_as": None, "action": "rewrite"}
    assert dec.decide(owner, row, {"d1": d}).action == "rewrite"
    assert dec.decide(other, row, {"d1": d}).action == "conflict"
    p = dec.decide(old, row, {"d1": d})
    assert p.action == "conflict" and p.guarded, "早于当前结论的话不能改写"
    # Relaying that the owner agreed is not the owner's own change.
    relayed = DecisionDraft(
        "m4",
        "q",
        "B 方案",
        user_id="user_c",
        name="用户C",
        time="2026-10-30T10:00:00+08:00",
        approved_by=["用户B"],
    )
    assert dec.decide(relayed, row, {"d1": d}).action == "conflict"


def test_complete_decision_update_requires_explicit_option_comparison():
    target = _decision()
    draft = DecisionDraft("m", "q", target.content, user_id="user_b")
    row = {"n": 1, "decision_id": target.id, "action": "join"}
    hub = Mock()
    hub.write.return_value = {"results": [row]}

    with pytest.raises(ModelError, match="same_as"):
        dec.update(hub, [draft], [target], "Topic", require_complete=True)

    row["same_as"] = None
    assert dec.update(hub, [draft], [target], "Topic", require_complete=True) == [row]
    row["same_as"] = "current"
    assert dec.update(hub, [draft], [target], "Topic", require_complete=True) == [row]


def test_resolve_needs_informed_on_every_item():
    d = _decision()
    d.conflicts = [dec.ConflictItem(1, "B 方案", "2026-10-30T10:00:00+08:00", ["user_c"], Source())]
    draft = DecisionDraft(
        "m",
        "q",
        "B 方案",
        final=True,
        listed=["A 方案"],
        user_id="user_b",
        name="用户B",
        time="2026-10-31T10:00:00+08:00",
    )
    partial = {
        "decision_id": "d1",
        "same_as": "c1",
        "action": "resolve",
        "informed": {"current": "A 方案"},
    }
    assert dec.decide(draft, partial, {"d1": d}).action == "join", "没把各项都说给他听，不拍板"
    repeated = {**partial, "informed": {"current": "A 方案", "c1": "A 方案"}}
    assert dec.decide(draft, repeated, {"d1": d}).action == "join"
    draft.listed = ["A 方案", "A  方案"]
    repeated = {**partial, "informed": {"current": "A 方案", "c1": "A  方案"}}
    assert dec.decide(draft, repeated, {"d1": d}).action == "join"
    malformed = {**partial, "informed": ["current", "c1"]}
    assert dec.decide(draft, malformed, {"d1": d}).action == "join"
    draft.listed = ["A 方案", "B 方案"]
    full = {**partial, "informed": {"current": "A 方案", "c1": "B 方案"}}
    plan = dec.decide(draft, full, {"d1": d})
    assert plan.action == "resolve"
    after, plan = dec.apply(d, plan, draft, "c")
    assert (
        after.content == "B 方案"
        and after.conflicts == []
        and [h.content for h in after.history] == ["A 方案"]
    )
    assert set(after.user_ids) == {"user_c", "user_b"}


def test_member_switching_item_moves_emptied_conflict_to_history():
    d = _decision()
    d.conflicts = [dec.ConflictItem(1, "B 方案", "t1", ["user_c"], Source())]
    draft = DecisionDraft(
        "m", "q", "A 方案", user_id="user_c", name="用户C", time="2026-10-31T10:00:00+08:00"
    )
    plan = dec.decide(
        draft, {"decision_id": "d1", "same_as": "current", "action": "join"}, {"d1": d}
    )
    after, plan = dec.apply(d, plan, draft, "c")
    assert after.conflicts == [] and after.history[0].content == "B 方案", (
        "被移空的不一致结论进历史，不凭空消失"
    )
    assert set(after.user_ids) == {"user_b", "user_c"}


def test_owner_switching_merges_into_that_item():
    """负责人是当前结论唯一的人，却改去支持某一项不一致结论：并入那一项，原结论进历史。"""
    d = _decision()
    d.user_ids = ["user_b"]
    d.conflicts = [dec.ConflictItem(1, "B 方案", "2026-10-30T10:00:00+08:00", ["user_c"], Source())]
    draft = DecisionDraft(
        "m", "q", "B 方案", user_id="user_b", name="用户B", time="2026-10-31T10:00:00+08:00"
    )
    plan = dec.decide(draft, {"decision_id": "d1", "same_as": "c1", "action": "join"}, {"d1": d})
    assert plan.action == "join"
    after, plan = dec.apply(d, plan, draft, "c")
    assert after.content == "B 方案" and after.conflicts == []
    assert set(after.user_ids) == {"user_b", "user_c"}
    assert after.history[0].content == "A 方案"


def test_owner_rewrite_adopting_a_conflict_absorbs_that_item():
    """负责人改写后的结论采纳了 c1 的立场：c1 的成员并进当前结论，c1 不再挂着，也不进历史。"""
    d = _decision()
    d.conflicts = [
        dec.ConflictItem(1, "B 方案", "2026-10-30T10:00:00+08:00", ["user_c"], Source()),
        dec.ConflictItem(2, "C 方案", "2026-10-30T11:00:00+08:00", ["user_d"], Source()),
    ]
    draft = DecisionDraft(
        "m", "q", "A 方案，并按 B 方案", user_id="user_b", name="用户B", time="2026-10-31"
    )
    row = {"decision_id": "d1", "same_as": None, "action": "rewrite", "adopts": "c1"}
    plan = dec.decide(draft, row, {"d1": d})
    assert plan.action == "rewrite" and plan.absorb == "c1"
    after, plan = dec.apply(d, plan, draft, "c")
    assert after.content == "A 方案，并按 B 方案"
    assert after.user_ids == ["user_b", "user_c"]
    assert [c.content for c in after.conflicts] == ["C 方案"], "只吸收 adopts 那一项"
    assert [h.content for h in after.history] == ["A 方案"], "被吸收的项不进历史"

    d.conflicts = d.conflicts[:1]
    after, _ = dec.apply(d, dec.decide(draft, row, {"d1": d}), draft, "c")
    assert after.conflicts == [] and set(after.user_ids) == {"user_b", "user_c"}


def test_adopts_is_ignored_unless_owner_rewrites_with_a_real_conflict_item():
    d = _decision()
    d.conflicts = [dec.ConflictItem(1, "B 方案", "2026-10-30T10:00:00+08:00", ["user_c"], Source())]
    owner = DecisionDraft("m", "q", "D 方案", user_id="user_b", name="用户B", time="2026-10-31")
    other = DecisionDraft("m", "q", "D 方案", user_id="user_e", name="用户E", time="2026-10-31")
    row = {"decision_id": "d1", "same_as": None, "action": "rewrite"}
    for adopts in (None, "current", "c9", ["c1"]):
        plan = dec.decide(owner, {**row, "adopts": adopts}, {"d1": d})
        assert plan.action == "rewrite" and plan.absorb == ""
        if adopts is not None:
            assert any("adopts" in why for why in plan.guarded)
    plan = dec.decide(other, {**row, "adopts": "c1"}, {"d1": d})
    assert plan.action == "conflict" and plan.absorb == "", "只有负责人改写才能吸收"


def test_complete_decision_update_accepts_missing_or_null_adopts():
    target = _decision()
    draft = DecisionDraft("m", "q", "B 方案", user_id="user_b")
    hub = Mock()
    for extra in ({}, {"adopts": None}, {"adopts": "c1"}):
        row = {"n": 1, "decision_id": target.id, "same_as": None, "action": "rewrite", **extra}
        hub.write.return_value = {"results": [row]}
        assert dec.update(hub, [draft], [target], "Topic", require_complete=True) == [row]
    assert "8. adopts：" in dec.DECISION_UPDATE
    assert "两条同时照做不矛盾，并且新决策已经包含了那一项的要求" in dec.DECISION_UPDATE


def test_invariant_owner_not_empty():
    d = _decision()
    d.user_ids = []
    with pytest.raises(InvariantError):
        d.check()


def test_sibling_rules_from_one_message_never_rewrite_each_other():
    d = _decision()
    d.source = Source("conv", "m-sample", "留样 125 克，保存 48 小时。")
    sibling = DecisionDraft(
        "m-sample",
        "留样 125 克，保存 48 小时。",
        "每道菜留样 125 克。",
        user_id="user_b",
        name="用户B",
        time="2026-10-30T10:00:00+08:00",
    )
    row = {"decision_id": "d1", "same_as": None, "action": "rewrite"}
    plan = dec.decide(sibling, row, {"d1": d})
    assert plan.action == "add" and plan.decision_id is None and plan.guarded
    later = DecisionDraft(
        "m-later",
        "q",
        "每道菜留样 150 克。",
        user_id="user_b",
        name="用户B",
        time="2026-10-30T10:00:00+08:00",
    )
    assert dec.decide(later, row, {"d1": d}).action == "rewrite"


# ── 经验 ───────────────────────────────────────────────────────────────────


def test_experience_guard():
    target = ExperienceCard(id="k", principle="1. 串行执行", exp_status=EXP_VERIFIED, signal="test")
    weak = ExperienceCard(principle="并行就行", exp_status=EXP_CANDIDATE, signal="none")
    assert exp.guard("refute", weak, target, None)[0] == "add_opposed", "没有证据不能推翻"
    assert exp.guard("update", weak, target, {"principle": "并行就行"})[0] == "add_opposed"
    strong = ExperienceCard(principle="读之前入队", exp_status=EXP_VERIFIED, signal="test")
    assert exp.guard("update", strong, target, {"principle": "读之前入队"})[0] == "update", (
        "有证据的 update 可以改"
    )
    eight = {"principle": "；".join(f"{i}. 步骤{i}" for i in range(1, 9))}
    assert exp.guard("update", strong, target, eight)[0] == "update", "8 步以内可以合并"
    oversized = {"principle": "；".join(f"{i}. 步骤{i}" for i in range(1, 10))}
    assert exp.guard("update", strong, target, oversized)[0] == "add_opposed", (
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
