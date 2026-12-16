"""Decision merge: one decision draft against the conclusions of its Topic and of recalled ones.

A conclusion that disagrees is kept as a conflict row; only an explicit change or an adoption
rewrites the current conclusion. The model only points at the decision and the item; the code
decides the action (`decision.decide`).
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_dbs.postgres_writer import stable_entry_id

from . import decision
from .add_limits import LIMITS, count_units, cut_at_sentence
from .judge import ModelError
from .merge_common import (
    _extend,
    _iso_utc,
    _submitters,
    _timeline_sources,
    _with_source,
    citation_keys,
    draft_source,
    normalized_text,
)
from .types import Decision, DecisionDraft, Episode


if TYPE_CHECKING:
    from .judge import ModelHub


def _topic_decision(item: dict, episode: dict, topic_id: str) -> Decision:
    payload = {
        **item,
        "space_id": episode["space_id"],
        "topic_ids": [topic_id],
        "time": _iso_utc(item.get("time")),
    }
    return Decision.from_node(item["id"], item["content"], {"project": payload})


def _decision_draft(item: dict, episode_id: str) -> DecisionDraft:
    return DecisionDraft(
        message_id=item["source_refs"][0]["message_id"],
        quote=item["quote"],
        content=item["content"],
        category=item.get("category")
        if item.get("category") in decision.CATEGORIES
        else "共同约定",
        change_reason=item.get("reason_quote"),
        user_id=item["authors"][0],
        name=item.get("author_name") or item["authors"][0],
        time=_iso_utc(item.get("chat_time")),
        submitter_ids=_submitters(item, item["source_refs"][0]["message_id"]),
        episode_id=episode_id,
        message_text=item.get("message_text"),
    )


_REPLACED_DECISION_KEYS = {"history", "conflicts", "sources", "content", "time"}


def _revision_text(name: str, old: str, new: str, limit: int | None = None) -> str:
    """「name 将结论从「old」改为「new」」within the timeline limit, shortening both sides alike."""
    limit = LIMITS.timeline if limit is None else limit
    text = f"{name} 将结论从「{old}」改为「{new}」"
    if count_units(text) <= limit:
        return text
    room = max((limit - count_units(f"{name} 将结论从「」改为「」")) // 2, 1)
    old, new = (cut_at_sentence(side, room)[0] for side in (old, new))
    return cut_at_sentence(f"{name} 将结论从「{old}」改为「{new}」", limit)[0]


def _addition_text(name: str, content: str, limit: int | None = None) -> str:
    """「name 新增结论「content」」within the timeline limit."""
    limit = LIMITS.timeline if limit is None else limit
    text = f"{name} 新增结论「{content}」"
    if count_units(text) <= limit:
        return text
    room = max(limit - count_units(f"{name} 新增结论「」"), 1)
    return cut_at_sentence(f"{name} 新增结论「{cut_at_sentence(content, room)[0]}」", limit)[0]


def _progress_record(
    topic_id: str,
    item: dict,
    episode: dict,
    plan: Any,
    *,
    content: str,
    decision_id: str,
    text: str,
) -> dict:
    """The timeline entry of one decision change; `derived_from` ties it to the decision row."""
    return {
        "id": stable_entry_id("timeline", f"{topic_id}:{item['draft_id']}:{plan.action}"),
        "content": text,
        "episode_id": episode["id"],
        "time": item.get("chat_time"),
        "user_ids": item["authors"],
        "source_refs": item["source_refs"],
        "sources": _timeline_sources(item, episode),
        "derived_from": decision_id,
        "derived_content": content,
    }


def _already_recorded(snapshot: dict, decision_id: str, content: str) -> bool:
    """This decision change already has its timeline entry (a re-merge under another draft)."""
    text = normalized_text(content)
    return any(
        row.get("derived_from") == decision_id
        and normalized_text(row.get("derived_content")) == text
        for row in snapshot.get("timeline") or []
    )


def _covered_by_timeline(snapshot: dict, episode_id: str, content: str) -> bool:
    """An Agent report of this Episode already states the conclusion: no record is synthesized."""
    text = normalized_text(content)
    return bool(text) and any(
        row.get("episode_id") == episode_id
        and not row.get("derived_from")
        and text in normalized_text(row.get("content"))
        for row in snapshot.get("timeline") or []
    )


_SAME_OBJECT = (
    "`new` 和 `existing` 是不是在给同一个对象定规则？对象指规则作用的那个具体事物，例如某个班次、"
    "某类货品、某个接口、某个命令、某个文件、某张报表或某个配置项。对象不同时（如早班和夜班、"
    "冷链货和冷冻货、写 README 和改表结构），即使规则写法一样、取值不同，也答 no；"
    "对象相同、只是做法或取值不同，答 yes。"
)

_RELEVANT = (
    "`candidates` 里 id 为 `{cid}` 的已有结论，和 `new` 是不是在给同一个对象定规则、说的是同一件事？"
    "对象不同时（如早班和夜班、导出和导入、写 README 和改表结构），即使写法相似也答 no；"
    "对象相同、只是做法或取值不同，答 yes。"
)

_MERGE_GATE = (
    "`proposal` 是按 `existing` 处理这条新说法后的结论。把它直接作为当前结论，是否会丢掉新说法或"
    "旧结论里的意思、或把两件不同的事并成一件？会就答 no，不会答 yes。"
)


def _relevant_decisions(hub: ModelHub, draft: Any, prior: list[Any]) -> list[Any]:
    """The candidates that rule on the same matter. Only an explicit no excludes one."""
    judge = getattr(hub, "judge", None)
    if judge is None or not prior:
        return prior
    state = {
        "new": {"content": draft.content, "quote": draft.quote},
        "candidates": [
            {
                "id": candidate.id,
                "content": candidate.content,
                "quote": next((s.quote for s in candidate.sources if s.quote), ""),
            }
            for candidate in prior
        ],
    }
    try:
        answers = judge(
            "dec.relevant",
            state,
            {
                f"rel:{candidate.id}": {
                    "type": "noul",
                    "question": _RELEVANT.format(cid=candidate.id),
                }
                for candidate in prior
            },
        )
    except ModelError:
        return prior
    return [
        candidate
        for candidate in prior
        if getattr((answers or {}).get(f"rel:{candidate.id}"), "value", None) != "no"
    ]


def _merge_gate(hub: ModelHub, draft: Any, target: Any, memory: Decision) -> bool:
    """Whether the merged conclusion may stand as current. Only an explicit no sends it to add."""
    judge = getattr(hub, "judge", None)
    if judge is None:
        return True
    state = {
        "new": {"content": draft.content, "quote": draft.quote},
        "existing": {"content": target.content},
        "proposal": {"content": memory.content},
    }
    try:
        answers = judge("dec.gate", state, {"keep": {"type": "noul", "question": _MERGE_GATE}})
    except ModelError:
        return True
    return getattr((answers or {}).get("keep"), "value", None) != "no"


def _same_object(hub: ModelHub, draft: Any, target: Any) -> bool:
    """False only when the judge says the two rule on different objects; any doubt keeps the plan."""
    judge = getattr(hub, "judge", None)
    if judge is None:
        return True
    state = {
        "new": {"content": draft.content, "quote": draft.quote},
        "existing": {
            "content": target.content,
            "quote": next((s.quote for s in target.sources if s.quote), ""),
        },
    }
    try:
        answers = judge(
            "dec.same_object",
            state,
            {"same": {"type": "noul", "route": "jev", "instructions": _SAME_OBJECT}},
        )
    except ModelError:
        return True
    return getattr((answers or {}).get("same"), "value", None) != "no"


def _add_decision(
    snapshot: dict,
    episode: dict,
    item: dict,
    topic_id: str,
    draft: Any,
    plan: Any,
    *,
    timeline: bool,
    touched: set[str] | None,
) -> None:
    """Write the draft as a new conclusion of the Topic, with its progress record."""
    conversation = episode.get("conversation_id") or ""
    memory = decision.new_decision(
        draft,
        Episode(space_id=episode["space_id"], id=episode["id"], conversation_id=conversation),
        [topic_id],
    )
    memory.id = stable_entry_id("decision", f"{topic_id}:{item['draft_id']}")
    # Multiple rejected revisions can fall back to the same draft. Preserve the first
    # addition and its progress record while still processing other revision targets.
    if any(row["id"] == memory.id for row in snapshot["decisions"]):
        return
    snapshot["decisions"].append(
        {
            "id": memory.id,
            **memory.to_project(),
            "origin_draft_id": item["draft_id"],
            "citations": list(item.get("citations") or []),
            "anchor_keys": citation_keys(item.get("citations"), snapshot),
        }
    )
    if touched is not None:
        touched.add(memory.id)
    if (
        timeline
        and not _already_recorded(snapshot, memory.id, memory.content)
        and not _covered_by_timeline(snapshot, episode["id"], memory.content)
    ):
        record = _progress_record(
            topic_id,
            item,
            episode,
            plan,
            content=memory.content,
            decision_id=memory.id,
            text=_addition_text(draft.name, memory.content),
        )
        snapshot["timeline"] = _extend(snapshot.get("timeline") or [], [record], "timeline")
        if touched is not None:
            touched.add(record["id"])


def _prepare_decision(
    hub: ModelHub,
    snapshot: dict,
    episode: dict,
    item: dict,
    *,
    timeline: bool = True,
    recalled: list[tuple[str, dict, dict]] | None = None,
    touched: set[str] | None = None,
    warnings: list[str] | None = None,
) -> None:
    """Merge one decision draft: add it, join an existing conclusion, record a disagreement,
    rewrite the current conclusion, or archive an earlier statement.

    A project memory holds conversations uploaded by many users. Conclusions that disagree —
    across users or within one user over time — are kept as conflict rows instead of being
    overwritten. `touched` receives the ids of the entries this draft wrote, for the
    entry-level retry."""
    topic_id = snapshot["id"]
    draft = _decision_draft(item, episode["id"])
    candidates = {
        row["id"]: _topic_decision(row, episode, topic_id) for row in snapshot["decisions"]
    }
    # Entries recalled from other Topics of the Space: the model judges them with this Topic's,
    # and a revision of one is written back to the Topic it lives in.
    homes = {row["id"]: snapshot for row in snapshot["decisions"]}
    for home_id, home, row in recalled or []:
        # A recalled row must be a conclusion: an experience card has no `content` and is
        # never a candidate here. Recall is filtered by kind upstream; this keeps one stray
        # row from failing the whole merge.
        if not isinstance(row.get("content"), str) or isinstance(row.get("card"), dict):
            if warnings is not None:
                warnings.append(f"RECALL_KIND_MISMATCH:{row.get('id')}")
            continue
        if row["id"] not in candidates:
            candidates[row["id"]] = _topic_decision(row, episode, home_id)
            homes[row["id"]] = home
    # Only conclusions about the same matter are worth comparing; an explicit no drops one
    # before the comparison, so a sibling rule is never mistaken for a revision.
    prior = _relevant_decisions(hub, draft, list(candidates.values()))
    kept = {candidate.id for candidate in prior}
    candidates = {key: value for key, value in candidates.items() if key in kept}
    homes = {key: value for key, value in homes.items() if key in kept}
    rows = _decision_rows(hub, draft, prior, snapshot["topic_name"])
    judge = getattr(hub, "judge", None)
    plans = []
    add_plan = None
    seen: set[str] = set()
    for row in rows:
        plan = decision.decide(draft, row, candidates, judge=judge)
        chosen = candidates.get(plan.decision_id or "")
        if (
            chosen is not None
            and plan.action == decision.OP_REWRITE
            and not _same_object(hub, draft, chosen)
        ):
            plan = decision.Plan(
                action=decision.OP_ADD,
                reason=plan.reason,
                guarded=[*plan.guarded, "新决策和那条决策的对象不同：按新增，不改定"],
            )
        if plan.action == decision.OP_ADD or not plan.decision_id:
            add_plan = add_plan or plan
            continue
        if plan.decision_id in seen:
            continue
        seen.add(plan.decision_id)
        plans.append(plan)
    if not plans:
        _add_decision(
            snapshot,
            episode,
            item,
            topic_id,
            draft,
            add_plan or decision.Plan(action=decision.OP_ADD),
            timeline=timeline,
            touched=touched,
        )
        return
    # Every conclusion this statement rules on is written: one add at most, and one plan per
    # target, so a correction is never applied twice.
    for plan in plans:
        _apply_plan(
            hub,
            snapshot,
            homes,
            candidates,
            episode,
            item,
            topic_id,
            draft,
            plan,
            timeline=timeline,
            touched=touched,
            warnings=warnings,
        )


def _decision_rows(hub: ModelHub, draft: Any, prior: list[Any], topic_name: str) -> list[dict]:
    """The model's comparison, one row per relevant conclusion.

    The first call sees the whole shortlist and names the conclusion the statement belongs to.
    Every other relevant conclusion is then asked about on its own: a statement that corrects
    two rules must not leave the second one silently untouched. The target named by the first
    call is not asked again.
    """
    if not prior:
        return [{}]
    rows = [decision.update(hub, [draft], prior, topic_name, require_complete=True)[0]]
    named = rows[0].get("decision_id")
    if named is None:
        # The shortlist saw every candidate and named none: asking each one again would only
        # spend calls on conclusions the statement does not rule on.
        return rows
    for candidate in prior:
        if candidate.id == named:
            continue
        rows.append(
            decision.update(hub, [draft], [candidate], topic_name, require_complete=True)[0]
        )
    return rows


def _apply_plan(
    hub: ModelHub,
    snapshot: dict,
    homes: dict,
    candidates: dict,
    episode: dict,
    item: dict,
    topic_id: str,
    draft: Any,
    plan: Any,
    *,
    timeline: bool,
    touched: set[str] | None,
    warnings: list[str] | None,
) -> None:
    """Apply one decision plan to the conclusion it names."""
    conversation = episode.get("conversation_id") or ""
    target = candidates.get(plan.decision_id or "")
    if target is None:
        return
    home = homes.get(target.id, snapshot)
    index = next(i for i, row in enumerate(home["decisions"]) if row["id"] == target.id)
    stored = home["decisions"][index]
    memory, plan = decision.apply(target, plan, draft, conversation)
    if memory is None:
        # The speaker already backs that option. Formation still needs the target
        # for a previously published ID, even though the statement is unchanged.
        if touched is not None:
            touched.add(target.id)
        return
    if plan.action in (decision.OP_REWRITE, decision.OP_JOIN) and not _merge_gate(
        hub, draft, target, memory
    ):
        # The merge would lose or distort a statement: keep both, as a new conclusion.
        if warnings is not None:
            warnings.append(f"GATE_REJECTED:{item['draft_id']}")
        _add_decision(
            snapshot,
            episode,
            item,
            topic_id,
            draft,
            decision.Plan(action=decision.OP_ADD, reason=plan.reason),
            timeline=timeline,
            touched=touched,
        )
        return
    if touched is not None:
        touched.add(target.id)
    statement = draft_source(draft, episode)
    cited = list(item.get("citations") or [])
    if plan.action == decision.OP_JOIN and plan.same_as in (None, "current"):
        # An additional statement backs the current conclusion.
        sources = _with_source(stored.get("sources") or [], statement)
        citations = list(dict.fromkeys([*(stored.get("citations") or []), *cited]))
    elif plan.action in (decision.OP_CONFLICT, decision.OP_JOIN, decision.OP_ARCHIVE):
        # The statement concerns a conflict or predates the conclusion: the current
        # conclusion keeps its provenance.
        sources = list(stored.get("sources") or [])
        citations = list(stored.get("citations") or [])
    else:
        # The current conclusion changed: its sources and citations start over; the old
        # conclusion went to history with its sources (or, for a resolution, the adopted
        # item brought its own).
        sources, citations = [statement], cited
        adopted = plan.merge_with or (plan.same_as if plan.same_as not in (None, "current") else "")
        if adopted:
            adopted_sources = [
                {**source.to_json(), "episode_id": source.episode_id or episode["id"]}
                for source in memory.sources
                if source.message_id != statement["message_id"]
                or source.quote != statement["quote"]
            ]
            sources = _with_source(adopted_sources, statement)
        if (
            timeline
            and memory.content != target.content
            and not _already_recorded(snapshot, memory.id, memory.content)
            and not _covered_by_timeline(snapshot, episode["id"], memory.content)
        ):
            record = _progress_record(
                topic_id,
                item,
                episode,
                plan,
                content=memory.content,
                decision_id=memory.id,
                text=_revision_text(draft.name, target.content, memory.content),
            )
            snapshot["timeline"] = _extend(snapshot.get("timeline") or [], [record], "timeline")
            if touched is not None:
                touched.add(record["id"])
    revised = {
        **{key: value for key, value in stored.items() if key not in _REPLACED_DECISION_KEYS},
        "id": memory.id,
        **memory.to_project(),
        "sources": sources,
        "citations": citations,
        "anchor_keys": citation_keys(citations, snapshot, home),
    }
    if home is not snapshot:
        # A revised entry of another Topic now belongs to this Episode's Topic too, so both
        # Topics read the conclusion this Episode settled.
        revised["topic_ids"] = list(dict.fromkeys([*(revised.get("topic_ids") or []), topic_id]))
    home["decisions"][index] = revised
