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
        sources=[Source("c", "m0", "A 方案")],
        user_labels={"user_b": "用户B"},
    )


def _draft(content="B 方案", message="m1", time="2026-10-30T10:00:00+08:00", **extra):
    return DecisionDraft(message, "q", content, user_id="user_b", name="用户B", time=time, **extra)


@pytest.mark.parametrize(
    ("row", "action", "target"),
    [
        ({"decision_id": None, "action": "add"}, "add", None),
        ({"decision_id": "d1", "action": "reaffirm"}, "join", "d1"),
        ({"decision_id": "d1", "action": "revise"}, "rewrite", "d1"),
        ({"decision_id": "d1", "action": "join"}, "join", "d1"),  # earlier vocabulary
        ({"decision_id": "d1", "action": "rewrite"}, "rewrite", "d1"),
        ({"decision_id": "d1", "action": "conflict"}, "rewrite", "d1"),
        ({"decision_id": "d9", "action": "revise"}, "add", None),  # not recalled
    ],
)
def test_decide_returns_the_guarded_action(row, action, target):
    plan = dec.decide(_draft(), row, {"d1": _decision()})
    assert (plan.action, plan.decision_id) == (action, target)


def test_another_users_different_conclusion_is_kept_as_a_conflict():
    d = _decision()
    other = DecisionDraft("m2", "改成 B", "B 方案", user_id="user_c", name="用户C",
                          time="2026-10-30T10:00:00+08:00", change_reason="A 方案太慢")  # fmt: skip
    plan = dec.decide(other, {"decision_id": "d1", "action": "revise"}, {"d1": d})
    assert plan.action == "conflict" and plan.guarded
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
    after, _ = dec.apply(d, dec.Plan(action="reaffirm", decision_id="d1"), later_draft, "c")
    assert (after.content, after.history) == ("A 方案", [])
    assert after.time == "2026-10-31T10:00:00+08:00"
    earlier, _ = dec.apply(d, dec.Plan(action="reaffirm"), _draft("A 方案", time="2026-10-01"), "c")
    assert earlier.time == d.time, "重申不把时间往回拨"
    newcomer = DecisionDraft("m5", "q", "A 方案", user_id="user_c", name="用户C", time="")
    joined, _ = dec.apply(d, dec.Plan(action="reaffirm"), newcomer, "c")
    assert joined.user_ids == ["user_b", "user_c"]


def test_a_late_older_statement_never_overrides_the_newer_conclusion():
    old = _draft(time="2026-10-28T10:00:00+08:00")
    plan = dec.decide(old, {"decision_id": "d1", "action": "revise"}, {"d1": _decision()})
    assert plan.action == dec.OP_SKIP and plan.guarded


def test_revising_to_the_same_text_is_a_join():
    same = _draft("A  方案")
    plan = dec.decide(same, {"decision_id": "d1", "action": "revise"}, {"d1": _decision()})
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


def test_complete_decision_update_requires_add_or_an_existing_decision():
    target = _decision()
    hub = Mock()

    def answer(**row):
        hub.write.return_value = {"results": [{"n": 1, **row}]}
        return dec.update(hub, [_draft()], [target], "Topic", require_complete=True)

    assert answer(decision_id=None, action="add")[0]["action"] == "add"
    assert answer(decision_id="d1", action="revise")[0]["action"] == "revise"
    assert answer(decision_id="d1", action="conflict")[0]["action"] == "conflict"
    assert answer(decision_id="d1", same_as="current", action="resolve")[0]["action"] == "resolve"
    for bad in (
        {"decision_id": None, "action": "revise"},
        {"action": "add"},
        {"decision_id": "d9", "action": "reaffirm"},
        {"decision_id": "d1", "action": "add"},
        {"decision_id": "d1", "same_as": "c9", "action": "join"},
        {"decision_id": "d1", "action": "skip"},
    ):
        with pytest.raises(ModelError, match="Decision update"):
            answer(**bad)


def test_decision_update_keeps_conflict_and_resolution_vocabulary():
    for word in ("same_as", "conflict", "resolve", "rewrite", "join", "adopts"):
        assert word in dec.DECISION_UPDATE
    assert "不同用户" in dec.DECISION_UPDATE and "同一位用户" in dec.DECISION_UPDATE


def test_invariant_owner_not_empty():
    d = _decision()
    d.user_ids = []
    with pytest.raises(InvariantError):
        d.check()


def test_sibling_rules_from_one_message_never_revise_each_other():
    d = _decision()
    d.sources = [Source("conv", "m-sample", "留样 125 克，保存 48 小时。")]
    sibling = _draft("每道菜留样 125 克。", message="m-sample")
    row = {"decision_id": "d1", "action": "revise"}
    plan = dec.decide(sibling, row, {"d1": d})
    assert plan.action == "add" and plan.decision_id is None and plan.guarded
    assert dec.decide(_draft("每道菜留样 150 克。", "m-later"), row, {"d1": d}).action == "rewrite"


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
