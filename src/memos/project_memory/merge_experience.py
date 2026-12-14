"""Experience merge: one experience draft against the cards of its Topic and of recalled ones.

`exp.merge` names the card this draft confirms, updates or refutes; the domain rule in
`experience` applies it, and the exported card keeps its history.
"""

from __future__ import annotations

from copy import deepcopy
from typing import TYPE_CHECKING

from memos.project_dbs.postgres_writer import stable_entry_id

from . import experience
from .add_entry_fields import (
    experience_conversation_id,
    experience_retired,
    experience_status,
    experience_user_id,
    experience_version,
)
from .judge import ModelError
from .merge_common import _submitters, citation_keys
from .types import (
    CARD_FIELDS,
    EXP_ACTIONS,
    EXP_ADD,
    EXP_CANDIDATE,
    EXP_FAILED,
    EXP_REFUTE,
    EXP_UPDATE,
    EXP_VERIFIED,
    ROLE_MEMBER,
    Episode,
    ExperienceCard,
    Msg,
)


if TYPE_CHECKING:
    from .judge import ModelHub


def _card_from(item: dict, episode: dict, topic_id: str) -> ExperienceCard:
    card = item.get("card") or {}
    return ExperienceCard(
        id=item["id"],
        space_id=episode["space_id"],
        topic_ids=[topic_id],
        **{key: deepcopy(card[key]) for key in CARD_FIELDS if key in card},
        exp_status=experience_status(item),
        node_status="archived" if experience_retired(item) else "activated",
        signal=item.get("signal") or "none",
        confidence=float(item.get("confidence") if item.get("confidence") is not None else 0.5),
        quality_score=item.get("quality_score"),
        version=int(item.get("version") or 1),
        time=item.get("time") or "",
        last_supported_at=item.get("last_supported_at") or "",
        author_ids=list(item.get("user_ids") or []),
        user_id=experience_user_id(item),
        session_id=experience_conversation_id(item),
        use_count=int(item.get("use_count") or 0),
        sources=deepcopy(item.get("sources") or []),
        history=deepcopy(item.get("history") or []),
    )


class _ExperienceSnapshot:
    """Apply the domain rule's writes to an in-memory set of cards."""

    def __init__(self, cards: list[ExperienceCard], evidence: dict) -> None:
        self.cards = {card.id: card for card in cards}
        self.evidence = evidence
        self.archived: dict[str, ExperienceCard] = {}
        self.modified: set[str] = set()

    def put_experience(self, card: ExperienceCard, expected_rev: int | None = None) -> None:
        del expected_rev
        if card.merged_into and card.node_status == "archived":
            self.archived[card.id] = card
            return
        self.cards[card.id] = card
        self.modified.add(card.id)
        if card.sources:
            card.sources[-1].update({key: value for key, value in self.evidence.items() if value})

    def export(self, card: ExperienceCard) -> dict:
        history = []
        for version in card.history:
            if archived := self.archived.get(version.get("archived_memory_id") or ""):
                # The superseded card version is folded in; no separate archived node is kept.
                version = {**version, "card": archived.card(), "time": archived.time}
            history.append(experience_version(version))
        # The Add write-table document's experiences[] item: retirement, author and
        # conversation are derived from confidence, user_ids and sources on read.
        return {
            "id": card.id,
            "card": card.card(),
            "version": card.version,
            "exp_status": card.exp_status,
            "signal": card.signal,
            "quality_score": card.quality_score,
            "confidence": card.confidence,
            "time": card.time,
            "user_ids": card.author_ids,
            "last_supported_at": card.last_supported_at,
            "use_count": card.use_count,
            "sources": deepcopy(card.sources),
            "history": history,
        }


_SAME_PRACTICE = (
    "`candidates` 里 id 为 `{cid}` 的经验卡，和 `new` 是不是在讲同一项可复用的做法？"
    "任务相同、做法不同（例如两种排查手段）答 no；做法相同，或只是补充证据、结果不同，答 yes。"
)

_MERGE_KEEP = (
    "`proposal` 是把这张新经验卡并入 `existing` 后的结果。它是否保留了新旧两边的全部证据，"
    "并且没有加入原文没有支持的内容？是就答 yes，否则答 no。"
)


def _card_view(card: ExperienceCard) -> dict:
    """A card as the judge reads it: the stored fields, long text shortened."""
    return {
        key: value[:400] if isinstance(value, str) else value
        for key, value in card.card().items()
        if value not in (None, "")
    }


def _relevant_cards(
    hub: ModelHub, card: ExperienceCard, candidates: list[ExperienceCard]
) -> list[ExperienceCard]:
    """The cards about the same practice. Only an explicit no excludes one."""
    judge = getattr(hub, "judge", None)
    if judge is None or not candidates:
        return candidates
    state = {
        "new": _card_view(card),
        "candidates": [{"id": other.id, **_card_view(other)} for other in candidates],
    }
    try:
        answers = judge(
            "exp.relevant",
            state,
            {
                f"same:{other.id}": {
                    "type": "noul",
                    "question": _SAME_PRACTICE.format(cid=other.id),
                }
                for other in candidates
            },
        )
    except ModelError:
        return candidates
    return [
        other
        for other in candidates
        if getattr((answers or {}).get(f"same:{other.id}"), "value", None) != "no"
    ]


def _merge_gate(
    hub: ModelHub, card: ExperienceCard, target: ExperienceCard | None, merged: dict | None
) -> bool:
    """Whether the merged card may replace the existing one. Only an explicit no blocks it."""
    judge = getattr(hub, "judge", None)
    if judge is None or target is None:
        return True
    state = {
        "new": _card_view(card),
        "existing": _card_view(target),
        "proposal": merged if merged is not None else _card_view(target),
    }
    try:
        answers = judge("exp.gate", state, {"keep": {"type": "noul", "question": _MERGE_KEEP}})
    except ModelError:
        return True
    return getattr((answers or {}).get("keep"), "value", None) != "no"


def _merge_replies(
    hub: ModelHub, card: ExperienceCard, candidates: list[ExperienceCard]
) -> list[dict]:
    """The model's merge answer, one per card this lesson touches.

    The first call sees every relevant card. When it names one, each other card is asked
    about on its own, so a lesson that confirms one practice and updates another is not
    reduced to the first. A card the second call does not name is left alone.
    """
    if not candidates:
        return [{"action": EXP_ADD}]
    replies = [experience.merge(hub, card, candidates)]
    named = replies[0].get("target_id")
    if not any(candidate.id == named for candidate in candidates):
        return replies
    for candidate in candidates:
        if candidate.id == named:
            continue
        reply = experience.merge(hub, card, [candidate])
        if reply.get("target_id") == candidate.id:
            replies.append(reply)
    return replies


def _prepare_experience(
    hub: ModelHub,
    snapshot: dict,
    episode: dict,
    draft: dict,
    *,
    recalled: list[tuple[str, dict, dict]] | None = None,
    touched: set[str] | None = None,
    warnings: list[str] | None = None,
) -> None:
    """Merge one experience draft into its Topic; `touched` receives the ids of the cards
    this draft added or revised, for the entry-level retry."""
    topic_id = snapshot["id"]
    payload = draft.get("card") or {}
    raw = {
        key: experience.redact(str(payload[key]))
        for key in CARD_FIELDS
        if key != "anchors" and payload.get(key)
    }
    raw.setdefault("task_intent", episode.get("episode_summary") or draft["content"])
    raw.setdefault("principle", experience.redact(draft["content"]))
    signal = payload.get("signal")
    if signal not in ("test", "build", "review", "user") or not payload.get("validation"):
        signal = "none"
    validation = payload.get("validation")
    # Extraction checks the validation against the whole Episode, tool output included;
    # drafts stored before that check fall back to their own quote.
    witnessed = payload.get("validation_witnessed")
    if witnessed is None:
        witnessed = isinstance(validation, str) and validation in draft.get("quote", "")
    if not isinstance(validation, str) or not witnessed:
        raw.pop("validation", None)
        signal = "none"
    status = payload.get("status")
    if status not in (EXP_VERIFIED, EXP_FAILED) or signal == "none":
        status = EXP_CANDIDATE
    card = ExperienceCard(
        id=stable_entry_id("experience", f"{topic_id}:{draft['draft_id']}"),
        signal=signal,
        exp_status=status,
        time=draft["chat_time"],
        **raw,
    )
    cards = [_card_from(row, episode, topic_id) for row in snapshot["experiences"]]
    # Cards recalled from other Topics: judged with this Topic's, revised in the Topic they
    # live in.
    homes = {row["id"]: snapshot for row in snapshot["experiences"]}
    for home_id, home, row in recalled or []:
        # A recalled row must be a card: a conclusion has no `card` and is never a candidate
        # here. Recall is filtered by kind upstream; this keeps one stray row from failing
        # the whole merge.
        if not isinstance(row.get("card"), dict):
            if warnings is not None:
                warnings.append(f"RECALL_KIND_MISMATCH:{row.get('id')}")
            continue
        if row["id"] not in homes:
            homes[row["id"]] = home
            cards.append(_card_from(row, episode, home_id))
    candidates = [item for item in cards if item.node_status == "activated"]
    # Only cards about the same practice are worth merging; an explicit no drops one.
    candidates = _relevant_cards(hub, card, candidates)
    replies = _merge_replies(hub, card, candidates)
    operations: list[tuple[str, ExperienceCard | None, dict | None, str]] = []
    applied: set[str] = set()
    added = False
    for reply in replies:
        action = reply.get("action")
        if action not in EXP_ACTIONS:
            raise ModelError("M05 returned an invalid Experience action")
        target = next((item for item in candidates if item.id == reply.get("target_id")), None)
        merged = reply.get("card") if isinstance(reply.get("card"), dict) else None
        if merged:
            merged = {
                key: experience.redact(val)
                for key, val in merged.items()
                if key in CARD_FIELDS and key != "anchors" and isinstance(val, str)
            }
        action, guard_reason = experience.guard(action, card, target, merged)
        if action in (EXP_UPDATE, EXP_REFUTE) and not _merge_gate(hub, card, target, merged):
            # The merge would drop or invent evidence: keep the existing card and add this one.
            if warnings is not None:
                warnings.append(f"GATE_REJECTED:{draft['draft_id']}")
            if added:
                continue
            action, merged, target = EXP_ADD, None, None
        if action in (EXP_ADD, "add_opposed"):
            # One new card at most: it is this lesson itself, not a per-target copy.
            if added:
                continue
            added = True
        elif target is not None:
            if target.id in applied:
                continue
            applied.add(target.id)
        operations.append((action, target, merged, reply.get("reason") or guard_reason))
    if not operations:
        operations = [(EXP_ADD, None, None, "")]
    reference = draft["source_refs"][0]
    author = draft["authors"][0]
    evidence = {
        "message_id": reference["message_id"],
        "chat_time": draft["chat_time"],
        "content": experience.redact(draft["quote"]),
        "user_ids": _submitters(draft, reference["message_id"]),
        "role": "assistant" if draft.get("origin") == "delegated" else "user",
    }
    if draft.get("signal") == "agent_note" and signal == "none":
        # Based on the Agent's <experience_note> and not verified by a result: the evidence says
        # so. A test, build, review or member signal is stronger and stays the signal.
        evidence["signal"] = "agent_note"
    scratch = _ExperienceSnapshot(cards, evidence)
    legacy = Episode(
        id=episode["id"],
        space_id=episode["space_id"],
        topic_ids=[topic_id],
        conversation_id=episode.get("conversation_id") or "",
        messages=[
            Msg(
                id=reference["message_id"],
                role=ROLE_MEMBER,
                text=draft["quote"],
                chat_time=draft["chat_time"],
                user_id=author,
            ),
        ],
    )
    for action, target, merged, reason in operations:
        experience.apply(scratch, legacy, card, action, target, merged, reason)
    # The new card, or every card this draft confirmed, updated or refuted, gains its citations.
    cited_ids = {
        card.id if action in (EXP_ADD, "add_opposed") else target.id
        for action, target, _merged, _reason in operations
        if action in (EXP_ADD, "add_opposed") or target is not None
    }
    for key, updated in scratch.cards.items():
        if key not in scratch.modified:
            continue
        result = scratch.export(updated)
        home = homes.get(key, snapshot)
        rows = list(home["experiences"])
        index = next((i for i, row in enumerate(rows) if row["id"] == key), None)
        prior = rows[index] if index is not None else {}
        cited = draft.get("citations") or [] if key in cited_ids else []
        if citations := list(dict.fromkeys([*(prior.get("citations") or []), *cited])):
            result["citations"] = citations
        keys = set(prior.get("anchor_keys") or []) | set(citation_keys(citations, snapshot, home))
        if keys:
            result["anchor_keys"] = sorted(keys)
        if home is not snapshot:
            # A revised card of another Topic now also belongs to this Episode's Topic.
            result["topic_ids"] = list(
                dict.fromkeys([*(result.get("topic_ids") or [home["id"]]), topic_id])
            )
        if index is None:
            rows.append(result)
        else:
            rows[index] = result
        home["experiences"] = rows
        if touched is not None:
            touched.add(key)
