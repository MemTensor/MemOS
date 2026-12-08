"""决策的合并、冲突记录与改定：Add 的 merge 阶段调用。抽取与核对在 add_extraction。

项目记忆里可能有多位用户上传的会话：同一件事可能由不同用户给出不同结论，同一用户也可能前后
给出不同结论。这些结论都要如实保留，由后来的人自己判断，Add 不替任何人裁决。

    ℳ  模型比对：找同一件事、相同结论、定动作             → update()
    𝒢  代码护栏：负责人、时间先后、同一条消息拆出的规则   → decide()
    𝒲  落库前的状态转移：加入、记冲突、改定、拍板解决     → apply()

一条决策在库里是一组行：当前结论（ACTIVE），旧结论（ARCHIVED）和尚未解决的不一致结论
（CONFLICT）作为子行挂在这条决策下。同一位用户同一时间只支持一项结论；支持另一项时从原来
那一项移出，移空的不一致结论进入 history。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from .add_limits import LIMITS, cut_at_sentence
from .judge import ModelError
from .prompts import DECISION_UPDATE
from .types import (
    ConflictItem,
    Decision,
    DecisionDraft,
    Episode,
    HistoryItem,
    InvariantError,
    Source,
    later,
)


if TYPE_CHECKING:
    from .judge import ModelHub


CATEGORIES = ("范围", "对外约定", "共同约定")

OP_ADD = "add"
OP_JOIN = "join"  # 采用或同意已有的一项结论
OP_CONFLICT = "conflict"  # 结论不同：记成尚未解决的不一致结论
OP_REWRITE = "rewrite"  # 负责人改定当前结论
OP_RESOLVE = "resolve"  # 明确拍板：以某一项为准，其余进 history
OP_SKIP = "skip"  # 负责人更早的表态：既不注意见也不记成新的不一致结论
# Earlier vocabulary, still understood.
OP_REAFFIRM = "reaffirm"  # = join current
OP_REVISE = "revise"  # = rewrite current
_ALIASES = {OP_REAFFIRM: OP_JOIN, OP_REVISE: OP_REWRITE}
ACTIONS = (OP_ADD, OP_JOIN, OP_CONFLICT, OP_REWRITE, OP_RESOLVE)
MODEL_ACTIONS = (*ACTIONS, OP_REAFFIRM, OP_REVISE)


def _action(raw: Any) -> str:
    action = str(raw or "")
    return _ALIASES.get(action, action)


# ── ℳ 模型比对 ───────────────────────────────────────────────────────────────


def update_inputs(
    drafts: list[DecisionDraft], decisions: list[Decision], topic_name: str
) -> dict[str, Any]:
    new = [
        {
            "n": i + 1,
            "name": d.name,
            "time": d.time,
            "content": d.content,
            "quote": cut_at_sentence(d.quote, LIMITS.quote)[0],
            "final": d.final,
            "approved_by": d.approved_by,
        }
        for i, d in enumerate(drafts)
    ]
    olds = []
    for dec in decisions:
        items = []
        for key, it in dec.items().items():
            items.append(
                {
                    "item": key,
                    "members": [dec.user_labels.get(u, u) for u in it.user_ids],
                    "time": it.time,
                    "text": it.content,
                    "quote": cut_at_sentence(
                        next((s.quote for s in it.sources if s.quote), ""), LIMITS.quote
                    )[0],
                }
            )
        # Recent superseded conclusions only help recognise the same matter; the prompt never
        # lets them be a same_as or an action target.
        history = [
            {
                "text": h.content,
                "members": [dec.user_labels.get(u, u) for u in h.user_ids],
                "quote": cut_at_sentence(
                    next((s.quote for s in h.sources if s.quote), ""), LIMITS.quote
                )[0],
            }
            for h in dec.history[-2:]
        ]
        olds.append({"id": dec.id, "topic": topic_name, "items": items, "history": history})
    return {"new": new, "decisions": olds}


def _require_complete_updates(
    rows: Any, count: int, decisions: list[Decision]
) -> list[dict[str, Any]]:
    if not isinstance(rows, list) or len(rows) != count:
        raise ModelError("Decision update must return one result for each Draft")
    candidates = {decision.id: decision for decision in decisions}
    by_n: dict[int, dict[str, Any]] = {}
    for row in rows:
        index = row.get("n") if isinstance(row, dict) else None
        if type(index) is not int or not 1 <= index <= count or index in by_n:
            raise ModelError("Decision update has an invalid or duplicate Draft number")
        target = row.get("decision_id")
        action = _action(row.get("action"))
        if action not in ACTIONS:
            raise ModelError("Decision update has an unknown action")
        if target is None:
            if "decision_id" not in row or action != OP_ADD:
                raise ModelError("Decision update must explicitly select add for a new Decision")
        elif action == OP_ADD:
            raise ModelError("Decision update must not name a target when adding a new Decision")
        elif not isinstance(target, str) or target not in candidates:
            raise ModelError("Decision update references a Decision outside the snapshot")
        else:
            same_as = row.get("same_as")
            if same_as is not None and (
                not isinstance(same_as, str) or same_as not in candidates[target].items()
            ):
                raise ModelError("Decision update references an unknown Decision option")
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
        by_n.get(i + 1, {"n": i + 1, "decision_id": None, "same_as": None, "action": OP_ADD})
        for i in range(len(drafts))
    ]


# ── 𝒢 代码护栏 ───────────────────────────────────────────────────────────────


@dataclass
class Plan:
    """一条新决策最终怎么处理。"""

    action: str
    decision_id: str | None = None
    same_as: str | None = None
    model_action: str = ""
    reason: str = ""
    guarded: list[str] = field(default_factory=list)  # 被护栏改掉的原因
    merge_with: str = ""  # rewrite 时并入某一项（负责人改投时由 apply 补）
    absorb: str = ""  # rewrite 时新结论已包含某一项不一致结论的立场


def decide(draft: DecisionDraft, row: dict[str, Any], candidates: dict[str, Decision]) -> Plan:
    """模型给的指向（decision_id、same_as）与动作，经代码护栏后的处理。"""
    model_action = _action(row.get("action"))
    plan = Plan(action=OP_ADD, model_action=model_action, reason=str(row.get("reason") or ""))
    did = row.get("decision_id")
    dec = candidates.get(did) if isinstance(did, str) else None
    if did and dec is None:
        plan.guarded.append(f"decision_id {did} 不在召回的决策里，按新增")
    if dec is None:
        return plan
    plan.decision_id = dec.id

    items = dec.items()
    same_as = row.get("same_as")
    if same_as is None:
        same_as = next(
            (key for key, it in items.items() if _same_text(it.content, draft.content)), None
        )
        if same_as is not None:
            plan.guarded.append(f"新结论与 {same_as} 相同，按采用那一项")
    if same_as is None and model_action == OP_JOIN:
        # "join" with no item named means the current conclusion.
        same_as = "current"
    if same_as and same_as not in items:
        plan.guarded.append(f"same_as {same_as} 不是这条决策里的项，按没有相同项")
        same_as = None
    plan.same_as = same_as

    if same_as is None and any(
        s.message_id and s.message_id == draft.message_id for s in dec.sources
    ):
        # One message stating several rules yields sibling decisions; a member does not revise
        # a rule with the next clause of the same sentence.
        plan.decision_id = None
        plan.guarded.append("同一条消息里拆出的另一条规则，按新增")
        return plan

    own = draft.user_id in dec.user_ids
    late = not (draft.time and dec.time and draft.time < dec.time)
    # Another member's ordinary statement that differs stays a disagreement; only an explicit
    # settlement ("就定这一项") lets them update the current conclusion (表结构例 2).
    settles = own or draft.final
    if same_as is not None:
        # Only a settlement closes an open disagreement; plain support for an option joins it.
        resolves = model_action == OP_RESOLVE and dec.conflicts and late and settles
        action = OP_RESOLVE if resolves else OP_JOIN
    elif settles and late:
        action = OP_REWRITE
    elif own:
        action = OP_SKIP
    else:
        action = OP_CONFLICT

    if model_action and model_action != action:
        why = {
            OP_JOIN: "与已有的一项结论相同",
            OP_CONFLICT: "结论不同：说话人不是当前结论的负责人，或表态早于当前结论",
            OP_REWRITE: "说话人是当前结论的负责人，且不早于当前结论",
            OP_RESOLVE: "同一件事有不一致结论，且明确以某一项为准",
            OP_SKIP: "说话人是当前结论的负责人，但这句话早于当前结论：不改写，也不记成新的一项",
        }[action]
        plan.guarded.append(f"模型给 {model_action}，代码改为 {action}：{why}")

    plan.action = action
    adopts = row.get("adopts")
    if adopts and action == OP_REWRITE:
        if isinstance(adopts, str) and adopts != "current" and adopts in items:
            plan.absorb = adopts
        else:
            plan.guarded.append(f"adopts {adopts} 不是这条决策里的不一致结论，不吸收")
    return plan


# ── 𝒲 状态转移 ─────────────────────────────────────────────────────────────


def new_decision(draft: DecisionDraft, ep: Episode, topic_ids: list[str]) -> Decision:
    d = Decision(
        space_id=ep.space_id,
        topic_ids=list(topic_ids),
        content=draft.content or "",
        time=draft.time,
        user_ids=[draft.user_id],
        sources=[
            Source(ep.conversation_id, draft.message_id, draft.quote, draft.submitter_ids, ep.id)
        ],
        category=draft.category,
        reason=draft.change_reason or "",
        user_labels={draft.user_id: draft.name},
    )
    d.check()
    return d


def apply(
    dec: Decision, plan: Plan, draft: DecisionDraft, conversation_id: str
) -> tuple[Decision | None, Plan]:
    """按状态转移表改一条决策。

    返回（改后的决策，实际执行的动作）。决策为 None 表示不写入（他已经在那一项里）。
    """
    out = Decision.from_node(dec.id, dec.content, {"project": dec.to_project()})
    u = draft.user_id
    out.user_labels[u] = draft.name
    source = Source(
        conversation_id, draft.message_id, draft.quote, draft.submitter_ids, draft.episode_id
    )
    new_item = ConflictItem(0, draft.content or "", draft.time, [u], [source])
    before = {c.seq: c.content for c in out.conflicts}
    h0 = len(out.history)
    absorbed: set[int] = set()

    def to_history(item: ConflictItem, reason: str, *, keep_id: bool = False) -> None:
        # A resolved conflict row is archived in place (it keeps its CONFLICT row id); a
        # copy split out of a row that stays a conflict must not carry that id.
        out.history.append(
            HistoryItem(
                len(out.history) + 1,
                item.content,
                item.time,
                list(item.user_ids),
                item.sources,
                reason,
                [source],
                item.id if keep_id else None,
            )
        )

    def move_out(keep: str | None) -> None:
        """一位用户只支持一项：从别的项移出；当前结论只剩他一人时不移；被移空的不一致结论进 history。"""
        if keep != "current" and u in out.user_ids and len(out.user_ids) > 1:
            out.user_ids.remove(u)
        for c in list(out.conflicts):
            if f"c{c.seq}" != keep and u in c.user_ids:
                # Keep the row as it was: the archived statement keeps its supporters and
                # sources, even though the moved member no longer supports it.
                archived = ConflictItem(c.seq, c.content, c.time, list(c.user_ids), list(c.sources))
                c.user_ids.remove(u)
                if not c.user_ids:
                    to_history(archived, f"{draft.name} 改为支持另一项结论")
                    out.conflicts.remove(c)

    action = _action(plan.action)
    if action == OP_SKIP:
        return None, plan
    if action == OP_JOIN and plan.same_as not in (None, "current"):
        target = plan.same_as
        if out.item_of(u) == target:
            return None, plan
        if u in out.user_ids and len(out.user_ids) == 1:
            # The speaker is the only owner of the current conclusion but now supports a
            # conflicting one: promote that item to current, the old one goes to history.
            action = OP_REWRITE
            plan = Plan(
                action=OP_REWRITE,
                decision_id=plan.decision_id,
                same_as=target,
                model_action=plan.model_action,
                reason=plan.reason,
                guarded=[
                    *plan.guarded,
                    "负责人改去支持某一项不一致结论：并入那一项，原结论进 history",
                ],
                merge_with=target,
            )

    if action == OP_JOIN:
        target = plan.same_as or "current"
        if target == "current":
            # Repeating a conclusion keeps the latest time; a member already there stays once.
            out.time = later(out.time, draft.time)
            if u not in out.user_ids:
                move_out("current")
                out.user_ids.append(u)
            supported = out
        else:
            if out.item_of(u) == target:
                return None, plan
            move_out(target)
            supported = out.conflict(target)
            supported.time = later(supported.time, draft.time)
            supported.user_ids.append(u)
        if source not in supported.sources:
            supported.sources.append(source)

    elif action == OP_CONFLICT:
        mine = out.item_of(u)
        if mine and mine.startswith("c"):
            c = out.conflict(mine)  # 他已有自己独占的一项：更新那一项
            if len(c.user_ids) == 1:
                # The replaced statement stays as history; the conflict row is rewritten.
                to_history(c, f"{draft.name} 改写了自己的不一致结论")
                c.content, c.time, c.sources = new_item.content, new_item.time, [source]
            else:
                move_out(None)
                out.conflicts.append(
                    ConflictItem(_next_seq(out), new_item.content, new_item.time, [u], [source])
                )
        else:
            move_out(None)
            out.conflicts.append(
                ConflictItem(_next_seq(out), new_item.content, new_item.time, [u], [source])
            )

    elif action == OP_REWRITE:
        to_history(out.items()["current"], draft.change_reason or "")
        if plan.merge_with:
            # Promote a conflicting conclusion to current; the old current goes to history and
            # the promoted row is archived with it.
            item = out.conflict(plan.merge_with)
            out.content, out.time, out.sources = item.content, item.time, item.sources
            out.user_ids = list(item.user_ids) + ([u] if u not in item.user_ids else [])
            out.conflicts = [x for x in out.conflicts if x.seq != item.seq]
            to_history(item, f"{draft.name} 以这一项为准", keep_id=True)
        else:
            out.content, out.time, out.sources, out.user_ids = (
                new_item.content,
                new_item.time,
                [source],
                [u],
            )
            out.reason = draft.change_reason or ""
            if plan.absorb:
                # The new conclusion already contains this item's stance: it is no longer a
                # disagreement, but the table keeps its row as history (status=1) beside the
                # old current row.
                item = out.conflict(plan.absorb)
                out.conflicts = [x for x in out.conflicts if x.seq != item.seq]
                out.user_ids += [x for x in item.user_ids if x != u]
                to_history(item, draft.change_reason or "当前结论已改写", keep_id=True)
                absorbed.add(item.seq)
        # A rewrite resolves every remaining disagreement: those rows become history.
        for c in out.conflicts:
            to_history(c, draft.change_reason or "当前结论已改写", keep_id=True)
        out.conflicts = []

    elif action == OP_RESOLVE:
        chosen_key = plan.same_as or "current"
        chosen = out.items()[chosen_key]
        reason = f"{draft.name} 确定以「{_short(chosen.content)}」为准"
        for key, it in out.items().items():
            if key != chosen_key:
                to_history(it, reason, keep_id=True)
        if chosen_key != "current":
            # The adopted conflict row is resolved too: the current row takes its content,
            # and the row itself becomes history.
            to_history(chosen, reason, keep_id=True)
        out.content, out.sources = chosen.content, chosen.sources
        out.user_ids = list(chosen.user_ids) + ([u] if u not in chosen.user_ids else [])
        out.time = draft.time
        out.conflicts = []

    else:
        raise ValueError(f"未知动作 {action}")

    if (
        action == OP_RESOLVE or (action == OP_REWRITE and plan.merge_with)
    ) and source not in out.sources:
        out.sources = [*out.sources, source]
    out.version += 1
    out.rev = dec.rev
    out.check()
    kept = {x.seq for x in out.conflicts} | absorbed
    gone = [c for s, c in before.items() if s not in kept]
    landed = {h.content for h in out.history[h0:]} | {out.content}
    for c in gone:
        if c not in landed:
            raise InvariantError(f"不变式 2：不一致结论「{c}」被移走但没有进 history")
    return out, plan


def _same_text(left: str | None, right: str | None) -> bool:
    return "".join((left or "").split()) == "".join((right or "").split())


def _next_seq(d: Decision) -> int:
    return max([c.seq for c in d.conflicts] + [0]) + 1


def _short(s: str, n: int = 24) -> str:
    return s if len(s) <= n else s[:n] + "…"
