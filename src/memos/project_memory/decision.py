"""决策的合并与改定（单用户场景）：Add 的 merge 阶段调用。抽取与核对在 add_extraction。

只保留一位用户使用 Agent 的场景（表结构评审 2026-12-01 修订、实现评审图 14）：没有多成员立场、
冲突项和裁决。一条新决策对已有决策只有三种处理：

    add       新增：一件新的事
    reaffirm  重申：同一结论再次确认——时间取较晚的、追加出处
    revise    改定：用户明确改成另一结论——旧结论连同出处进 history

    ℳ  模型比对：找同一件事、定动作                    → update()
    𝒢  代码护栏：同一消息拆出的规则、晚到的旧表态        → decide()
    𝒲  落库前的状态转移                                → apply()

召回范围：只在这一段归到的主题里。召回为空时不调模型，直接新增。Add 不再写冲突子行（status 2）。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .add_limits import LIMITS, cut_at_sentence
from .judge import ModelError
from .prompts import DECISION_UPDATE
from .types import (
    Decision,
    DecisionDraft,
    Episode,
    HistoryItem,
    InvariantError,
    Source,
    later,
    time_key,
)


if TYPE_CHECKING:
    from .judge import ModelHub


CATEGORIES = ("范围", "对外约定", "共同约定")

OP_ADD = "add"
OP_REAFFIRM = "reaffirm"
OP_REVISE = "revise"
OP_SKIP = "skip"  # code only: a late, older statement never overrides a newer conclusion
ACTIONS = (OP_ADD, OP_REAFFIRM, OP_REVISE)
# Earlier model vocabulary, still understood: joining the conclusion reaffirms it, rewriting it
# revises it.
_ALIASES = {"join": OP_REAFFIRM, "rewrite": OP_REVISE}


def _action(row: dict[str, Any]) -> str:
    raw = str(row.get("action") or "")
    return _ALIASES.get(raw, raw)


# ── ℳ 模型比对 ───────────────────────────────────────────────────────────────


def update_inputs(
    drafts: list[DecisionDraft], decisions: list[Decision], topic_name: str
) -> dict[str, Any]:
    new = [
        {
            "n": i + 1,
            "time": d.time,
            "content": d.content,
            "quote": cut_at_sentence(d.quote, LIMITS.quote)[0],
        }
        for i, d in enumerate(drafts)
    ]
    olds = []
    for dec in decisions:
        # Recent superseded conclusions only help recognise the same matter; the prompt never
        # lets them be an action target.
        history = [
            {"text": h.content, "quote": cut_at_sentence(h.source.quote or "", LIMITS.quote)[0]}
            for h in dec.history[-2:]
        ]
        olds.append(
            {
                "id": dec.id,
                "topic": topic_name,
                "time": dec.time,
                "content": dec.content,
                "quote": cut_at_sentence(dec.source.quote or "", LIMITS.quote)[0],
                "history": history,
            }
        )
    return {"new": new, "decisions": olds}


def _require_complete_updates(
    rows: Any, count: int, decisions: list[Decision]
) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or len(rows) != count:
        raise ModelError("Decision update must return one result for each Draft")
    candidates = {decision.id for decision in decisions}
    by_n: dict[int, dict[str, Any]] = {}
    for row in rows:
        index = row.get("n") if isinstance(row, dict) else None
        if type(index) is not int or not 1 <= index <= count or index in by_n:
            raise ModelError("Decision update has an invalid or duplicate Draft number")
        target = row.get("decision_id")
        action = _action(row)
        if target is None:
            if "decision_id" not in row or action != OP_ADD:
                raise ModelError("Decision update must explicitly select add for a new Decision")
        elif not isinstance(target, str) or target not in candidates:
            raise ModelError("Decision update references a Decision outside the snapshot")
        elif action not in (OP_REAFFIRM, OP_REVISE):
            raise ModelError("Decision update must reaffirm or revise an existing Decision")
        by_n[index] = row
    return [by_n[index] for index in range(1, count + 1)]


def update(
    hub: ModelHub,
    drafts: list[DecisionDraft],
    decisions: list[Decision],
    topic_name: str,
    *,
    require_complete: bool = False,
) -> list[dict[str, Any]]:
    out = hub.write("dec.update", DECISION_UPDATE, update_inputs(drafts, decisions, topic_name))
    if require_complete:
        return _require_complete_updates(out.get("results"), len(drafts), decisions)
    rows = [r for r in out.get("results") or [] if isinstance(r, dict)]
    by_n = {int(r.get("n", 0) or 0): r for r in rows}
    return [
        by_n.get(i + 1, {"n": i + 1, "decision_id": None, "action": OP_ADD})
        for i in range(len(drafts))
    ]


# ── 𝒢 代码护栏 ───────────────────────────────────────────────────────────────


@dataclass
class Plan:
    """一条新决策最终怎么处理。"""

    action: str
    decision_id: str | None = None
    model_action: str = ""
    reason: str = ""
    guarded: list[str] = field(default_factory=list)  # 被护栏改掉的原因


def _same_text(left: str | None, right: str | None) -> bool:
    return "".join((left or "").split()) == "".join((right or "").split())


def decide(draft: DecisionDraft, row: dict[str, Any], candidates: dict[str, Decision]) -> Plan:
    """模型给的指向（decision_id）与动作，经代码护栏后的处理。"""
    model_action = str(row.get("action") or "")
    plan = Plan(action=OP_ADD, model_action=model_action, reason=str(row.get("reason") or ""))
    did = row.get("decision_id")
    dec = candidates.get(did) if isinstance(did, str) else None
    if did and dec is None:
        plan.guarded.append(f"decision_id {did} 不在召回的决策里，按新增")
    action = _action(row)
    if dec is None or action == OP_ADD:
        return plan
    plan.decision_id = dec.id
    if action not in (OP_REAFFIRM, OP_REVISE):
        plan.guarded.append(f"模型给 {model_action}，按重申处理")
        action = OP_REAFFIRM
    if action == OP_REVISE and _same_text(draft.content, dec.content):
        plan.guarded.append("新结论与当前结论相同，按重申")
        action = OP_REAFFIRM
    if action == OP_REVISE and dec.source.message_id and dec.source.message_id == draft.message_id:
        # One message stating several rules yields sibling decisions; the user does not revise
        # a rule with the next clause of the same sentence.
        plan.decision_id = None
        plan.guarded.append("同一条消息里拆出的另一条规则，按新增")
        return plan
    if action == OP_REVISE and time_key(draft.time) < time_key(dec.time):
        plan.guarded.append("早于当前结论的旧表态，不覆盖更新的结论")
        action = OP_SKIP
    plan.action = action
    return plan


# ── 𝒲 状态转移 ─────────────────────────────────────────────────────────────


def new_decision(draft: DecisionDraft, ep: Episode, topic_id: str) -> Decision:
    d = Decision(
        space_id=ep.space_id,
        topic_id=topic_id,
        content=draft.content or "",
        time=draft.time,
        user_ids=[draft.user_id],
        source=Source(ep.conversation_id, draft.message_id, draft.quote),
        category=draft.category,
        reason=draft.change_reason or "",
        user_labels={draft.user_id: draft.name},
    )
    d.check()
    return d


def apply(dec: Decision, plan: Plan, draft: DecisionDraft, conversation_id: str) -> Decision:
    """重申或改定一条决策，返回改后的决策（输入不变）。

    重申：时间取较晚的一次，提交人补上说话人；出处由调用方追加。
    改定：当前结论连同出处、提交人进 history（reason 为改定原因，change_source 为改定原话），
    新结论成为当前结论。
    """
    out = Decision.from_node(dec.id, dec.content, {"project": dec.to_project()})
    user = draft.user_id
    out.user_labels[user] = draft.name
    statement = Source(conversation_id, draft.message_id, draft.quote)
    if plan.action == OP_REAFFIRM:
        out.time = later(out.time, draft.time)
        if user not in out.user_ids:
            out.user_ids.append(user)
    elif plan.action == OP_REVISE:
        out.history.append(
            HistoryItem(
                len(out.history) + 1,
                out.content,
                out.time,
                list(out.user_ids),
                out.source,
                draft.change_reason or "",
                statement,
            )
        )
        out.content, out.time, out.source, out.user_ids = (
            draft.content or "",
            draft.time,
            statement,
            [user],
        )
        out.reason = draft.change_reason or ""
    else:
        raise ValueError(f"未知动作 {plan.action}")
    out.version += 1
    out.rev = dec.rev
    if not out.user_ids:
        raise InvariantError("当前结论的提交人不能为空")
    return out
