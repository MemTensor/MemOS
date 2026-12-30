"""Merge each experience draft once across its assigned Topics and recalled cards."""

from __future__ import annotations

import contextvars

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from typing import TYPE_CHECKING

from memos.log import get_logger
from memos.project_dbs.postgres_writer import stable_entry_id

from . import config, experience, experience_history
from .add_entry_fields import (
    experience_conversation_id,
    experience_retired,
    experience_status,
    experience_user_id,
    experience_version,
)
from .config import experience_prefilter_enabled
from .entry_checkpoint import memo
from .entry_recall import DEFAULT_LIMIT
from .experience_action import MODIFICATIONS, operation, reuse
from .experience_scope import prepare_splits, resolve_retries, select_scope
from .judge import ModelError, ModelOutputError, log_model_issue, model_failure_category, noul
from .merge_common import _submitters, citation_keys, cited_anchors, rejected_keys
from .topic_context import _number, invalid_action_retries, topic_cards
from .types import (
    CARD_FIELDS,
    EXP_ACTIONS,
    EXP_ADD,
    EXP_CANDIDATE,
    EXP_CONFIRM,
    EXP_FAILED,
    EXP_UPDATE,
    EXP_VERIFIED,
    MERGE_CARD_FIELDS,
    ROLE_MEMBER,
    Episode,
    ExperienceCard,
    Msg,
    time_key,
)


logger = get_logger(__name__)


if TYPE_CHECKING:
    from .judge import ModelHub


def _card_from(item: dict, episode: dict, topic_id: str) -> ExperienceCard:
    card = item.get("card") or {}
    return ExperienceCard(
        id=item["id"],
        space_id=episode["space_id"],
        topic_ids=list(item.get("topic_ids") or [topic_id]),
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
            card.sources[-1].update(
                {
                    key: value
                    for key, value in self.evidence.items()
                    if value or key == "message_seq"
                }
            )

    def apply(
        self,
        episode: Episode,
        incoming: ExperienceCard,
        action: str,
        target: ExperienceCard | None,
        merged: dict | None,
        reason: str,
        revision: str | None,
    ) -> None:
        snapshot = self
        if target is not None and revision and self.cards[target.id] is not target:
            snapshot = _ExperienceSnapshot([target], self.evidence)
        experience.apply(
            snapshot,
            episode,
            incoming,
            action,
            target,
            merged,
            reason,
            message_seq=self.evidence.get("message_seq"),
        )
        if snapshot is not self:
            assert target is not None and revision
            experience_history.append(self.cards[target.id], revision, target)
            self.modified.add(target.id)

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
            "revision_id": experience.revision_id(card),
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


_SAME_PRACTICE = """Is `new` a potential update to the card with id `{cid}` in `candidates`?

Identify the subject and domain from both cards' Topic titles and summaries, recent timeline
events, conversation summaries and source text. For different domains (e.g. contracts and
developer documentation), answer no. Without a formal Topic, use episode_summary,
source_excerpt and candidate topics.

Compare task and problem. For clearly different problems, answer no. For similar tasks with
the same problem, answer yes even if the conditions differ. Otherwise answer yes if any apply:
1. Both cards describe the same practice or solution.
2. The new card extends, refines, improves or corrects the existing practice.
3. It adds validation results, conditions, limitations or failure cases.
4. It supplies evidence that could refute the existing practice.

Do not rely solely on Topic membership, specific paths or wording. Filter out only clearly
unrelated experiences. Leave the choice of merge action to the next stage."""


def _card_view(card: ExperienceCard) -> dict:
    """A card as the judge reads it: the stored fields, long text shortened."""
    width = _number("EXPERIENCE_CONTEXT_CHARS", config.S4_EXPERIENCE_CONTEXT_CHARS)
    return {
        key: value[:width] if isinstance(value, str) else value
        for key, value in card.card().items()
        if value not in (None, "")
    }


def _relevant_cards(
    hub: ModelHub,
    card: ExperienceCard,
    candidates: list[ExperienceCard],
    context: dict | None = None,
) -> list[ExperienceCard]:
    """Keep potential updates, including corrections. Only an explicit no excludes a card."""
    judge = getattr(hub, "judge", None)
    if judge is None or not candidates:
        return candidates
    state = {
        "new": {**_card_view(card), **(context or {}).get(card.id, {})},
        "candidates": [
            {"id": other.id, **_card_view(other), **(context or {}).get(other.id, {})}
            for other in candidates
        ],
    }
    questions = {
        f"same:{candidate.id}": noul(_SAME_PRACTICE.format(cid=candidate.id))
        for candidate in candidates
    }
    rejected = rejected_keys(judge, "exp.relevant", state, questions)
    return [candidate for candidate in candidates if f"same:{candidate.id}" not in rejected]


_BATCH_SIZE = config.S4_EXPERIENCE_BATCH_SIZE
_MAX_WORKERS = config.S4_EXPERIENCE_WORKERS


def _validate_action(reply: dict) -> None:
    """Check the full action contract on the first response for a target."""
    if set(reply) - {
        "confirmed_fields",
        "target_revision_id",
        "topic_ids",
    } != {
        "action",
        "target_id",
        "card",
        "reason",
    }:
        raise ModelError("exp.merge returned an incomplete action")
    action, merged = reply["action"], reply["card"]
    if (
        not isinstance(action, str)
        or action not in EXP_ACTIONS
        or not isinstance(reply["reason"], str)
        or not reply["reason"].strip()
    ):
        raise ModelError("exp.merge returned an invalid action or reason")
    if "confirmed_fields" in reply:
        fields = reply["confirmed_fields"]
        if (
            action != EXP_CONFIRM
            or not isinstance(fields, list)
            or not fields
            or any(not isinstance(f, str) or f not in MERGE_CARD_FIELDS for f in fields)
        ):
            raise ModelError("exp.merge returned invalid confirmed_fields")
    if action in (EXP_CONFIRM, EXP_ADD):
        if merged is not None:
            raise ModelError("add/confirm require a null card")
        return
    if not isinstance(merged, dict) or set(merged) != set(MERGE_CARD_FIELDS):
        raise ModelError("exp.merge returned an incomplete card")
    if any(
        not isinstance(merged[k], str) or not merged[k].strip()
        for k in ("task", "problem", "apply_steps")
    ):
        raise ModelError("exp.merge omitted a required card field")
    if any(
        merged[k] is not None and not isinstance(merged[k], str)
        for k in ("apply_conditions", "failed_attempt", "why", "validation")
    ):
        raise ModelError("exp.merge returned invalid card text")


def _rewrite(reply: dict, previous: dict) -> dict:
    """The first attempt selected the operation. Accept just the card text on retry."""
    card = reply.get("card")
    if not isinstance(card, dict):
        raise ModelError("exp.merge rewrite requires a card")
    text = {
        field: value
        for field in MERGE_CARD_FIELDS
        if isinstance(value := card.get(field), str) and value.strip()
    }
    if not text:
        raise ModelError("exp.merge rewrite requires card text")
    topic_ids = reply.get("topic_ids")
    reason = reply.get("reason") or previous.get("reason")
    return {
        "target_id": reply["target_id"],
        "target_revision_id": reply.get("target_revision_id"),
        "action": previous["action"],
        "topic_ids": previous.get("topic_ids") if topic_ids is None else topic_ids,
        "card": text,
        "reason": reason if isinstance(reason, str) and reason.strip() else previous["action"],
    }


def _repair_actions(
    hub: ModelHub,
    card: ExperienceCard,
    batch: list[ExperienceCard],
    quote: str | None,
    context: dict | None = None,
    *,
    index: int,
) -> list[dict]:
    """Keep valid siblings and repair only the outstanding candidate(s).

    A skipped batch must remain distinct from an explicit no-match, including
    when the result is checkpointed or combined with other candidate batches.
    """
    accepted = {}
    rewrites = {}
    pending = batch
    feedback = None
    attempts = 1 + invalid_action_retries()

    def report(action: str, error: ModelError) -> None:
        log_model_issue(
            "exp.merge",
            model_failure_category(error),
            action=action,
            attempt=attempt,
            error=error,
            index=index,
            count=len(pending),
        )

    for attempt in range(1, attempts + 1):
        failure = None
        try:
            replies = experience.merge(
                hub,
                card,
                pending,
                quote=quote,
                validation_error=feedback,
                full_rewrites={k: v["action"] for k, v in rewrites.items()},
                context=context,
            )
        except ModelOutputError as exc:
            failure = exc
            replies = []
        except ModelError as exc:
            report("propagate", exc)
            raise
        available = {c.id: c for c in pending}
        previous = rewrites.copy()
        invalid = set()
        unaddressed = not isinstance(replies, list) or not replies
        if unaddressed:
            failure = failure or ModelError("exp.merge requires a non-empty array")
            replies = []
        for reply in replies:
            try:
                if not isinstance(reply, dict):
                    raise ModelError("exp.merge returned an incomplete action")
                target = reply.get("target_id")
                kind = reply.get("action")
                if kind == EXP_ADD and target is None:
                    if len(replies) > 1 or previous:
                        raise ModelError("ordinary add cannot accompany a match")
                elif not isinstance(target, str) or target not in available:
                    raise ModelError("exp.merge returned an out-of-batch target")
                rewrite = previous.get(target)
                if kind is None or (isinstance(kind, str) and not kind.strip()):
                    kind = rewrite["action"] if rewrite else EXP_UPDATE
                    reply = {**reply, "action": kind}
                if rewrite and kind != rewrite["action"]:
                    raise ModelError("exp.merge rewrite must keep the selected operation")
                if target in accepted:
                    raise ModelError("only one action per target is allowed")
                revision = reply.get("target_revision_id")
                visible = (context or {}).get(target, {})
                if revision is not None and (
                    reply["action"] == EXP_ADD
                    or not isinstance(revision, str)
                    or revision != visible.get("revision_id")
                ):
                    raise ModelError("exp.merge must use the displayed revision only")
                if visible.get("pinned") and reply["action"] != EXP_ADD:
                    reply = {**reply, "target_revision_id": visible["revision_id"]}
                elif revision is not None:
                    # Echoing a displayed ID does not turn a latest edit into a pinned one.
                    reply = {**reply, "target_revision_id": None}
                if rewrite:
                    reply = _rewrite(reply, rewrite)
                if isinstance(kind, str) and kind in MODIFICATIONS:
                    assigned = [t["id"] for t in (context or {}).get(card.id, {}).get("topics", ())]
                    split = select_scope(reply, available[target].topic_ids, assigned)
                    if rewrite:
                        if split != rewrite["split_topics"]:
                            raise ModelError("exp.merge rewrite must keep the selected topics")
                    else:
                        # Bind only edits with a valid target, revision and membership.
                        rewrites[target] = {**reply, "split_topics": split}
                        _validate_action(reply)
                    reply = {**reply, "split_topics": split}
                else:
                    _validate_action(reply)
                    if reply.get("confirmed_fields") and any(
                        not getattr(available[target], f) for f in reply["confirmed_fields"]
                    ):
                        raise ModelError("exp.merge cannot confirm absent content")
                accepted[target] = reply
                rewrites.pop(target, None)
            except ModelError as exc:
                item = reply if isinstance(reply, dict) else {}
                target = item.get("target_id")
                failure = exc
                if isinstance(target, str) and target in available:
                    invalid.add(target)
                else:
                    unaddressed = True
        if rewrites:
            # A partial correction may silently omit another pending edit.
            invalid.update(rewrites)
            failure = failure or ModelError("exp.merge omitted a requested rewrite")
        if failure is None:
            break
        remaining = [
            c for c in pending if c.id not in accepted and (unaddressed or c.id in invalid)
        ]
        if not remaining or attempt == attempts:
            report("skip", failure)
            logger.warning(
                "Invalid experience action skipped index=%d count=%d attempt=%d",
                index,
                len(pending),
                attempt,
            )
            return [*accepted.values(), {"action": "dropped"}]
        report("retry", failure)
        feedback = (
            "Return a non-empty JSON array of Experience actions."
            if isinstance(failure, ModelOutputError)
            else str(failure)
        )
        pending = remaining
    return list(accepted.values())


def _merge_batch(
    hub: ModelHub,
    card: ExperienceCard,
    batch: list[ExperienceCard],
    quote: str | None,
    context: dict | None = None,
    retries: dict[str, str] | None = None,
    index: int = 0,
) -> list[dict]:
    def invoke():
        for candidate in batch:
            if did := (retries or {}).get(candidate.id):
                logger.info(
                    "s4_modify_model_retry entry_type=experience draft_id=%s target=%s",
                    did,
                    candidate.id,
                )
        return _repair_actions(hub, card, batch, quote, context, index=index)

    return memo(
        "exp.merge",
        [
            2,  # Earlier checkpoints could include edits synthesized from the draft.
            experience.merge_payload(card, batch, quote=quote, context=context),
            [candidate.topic_ids for candidate in batch],
        ],
        invoke,
    )


def _merge_replies(
    hub: ModelHub,
    card: ExperienceCard,
    candidates: list[ExperienceCard],
    *,
    quote: str | None = None,
    context: dict | None = None,
    retries: dict[str, str] | None = None,
) -> list[dict]:
    if not candidates:
        return [{"action": EXP_ADD}]
    if len(candidates) <= _BATCH_SIZE:
        return _merge_batch(hub, card, candidates, quote, context, retries)
    with ThreadPoolExecutor(max_workers=_MAX_WORKERS) as pool:
        futures = [
            pool.submit(
                contextvars.copy_context().run,
                _merge_batch,
                hub,
                card,
                candidates[i : i + _BATCH_SIZE],
                quote,
                context,
                retries,
                i // _BATCH_SIZE,
            )
            for i in range(0, len(candidates), _BATCH_SIZE)
        ]
        # Consume in candidate order, regardless of which worker finishes first.
        return [reply for future in futures for reply in future.result()]


def _message_seq(draft: dict) -> int | None:
    seq = draft.get("message_seq")
    if seq is None:
        seq = draft["source_refs"][0].get("message_seq")
    return seq if type(seq) is int else None


def _ordered_drafts(work: dict) -> list[tuple[dict, dict]]:
    """Keep other conversations in place. Only a shared sequence can break a time tie."""
    ordered = sorted(work.values(), key=lambda pair: time_key(pair[1].get("chat_time")))
    ties = {}
    for index, (episode, draft) in enumerate(ordered):
        seq = _message_seq(draft)
        if seq is not None and (conversation := episode.get("conversation_id")):
            key = time_key(draft.get("chat_time")), conversation
            ties.setdefault(key, []).append((seq, index))
    for positions in ties.values():
        if len(positions) < 2:
            continue
        items = [ordered[index] for _, index in sorted(positions)]
        for (_, index), item in zip(positions, items, strict=True):
            ordered[index] = item
    return ordered


def _prepare_experience(
    hub: ModelHub,
    episode: dict,
    draft: dict,
    topic_ids: list[str],
    rows: dict[str, dict],
    candidates: list[ExperienceCard],
    anchors: list[dict],
    warnings: list[str],
    topics: dict[str, dict],
    actions: dict[str, dict],
) -> dict[str, dict]:
    """Apply one draft to a detached set of cards. Return only the changed rows."""
    payload = draft.get("card") or {}
    raw = {
        key: experience.redact(str(payload[key])) for key in MERGE_CARD_FIELDS if payload.get(key)
    }
    raw.setdefault("task", episode.get("episode_summary") or draft["content"])
    raw.setdefault("apply_steps", experience.redact(draft["content"]))
    signal = payload.get("signal")
    if signal not in ("test", "build", "review", "user") or not payload.get("validation"):
        signal = "none"
    validation = payload.get("validation")
    # Extraction checks the validation against the whole Episode, tool output included;
    # drafts stored before that check fall back to their own quote.
    witnessed = payload.get("validation_witnessed")
    if witnessed is None:
        witnessed = isinstance(validation, str) and validation in draft.get("quote", "")
    if not isinstance(validation, str) or not validation.strip() or witnessed is not True:
        raw.pop("validation", None)
        signal = "none"
    status = payload.get("status")
    if status != EXP_VERIFIED or signal == "none":
        status = EXP_CANDIDATE
    card = ExperienceCard(
        id=stable_entry_id("experience", draft["draft_id"]),
        signal=signal,
        exp_status=status,
        time=draft["chat_time"],
        **raw,
    )
    reference = draft["source_refs"][0]
    source_quote = draft.get("quote") or ""
    redacted = experience.redact(source_quote)
    context = {}
    width = _number("EXPERIENCE_CONTEXT_CHARS", config.S4_EXPERIENCE_CONTEXT_CHARS)
    context[card.id] = {
        "topics": topic_cards(topics, topic_ids),
        "episode_summary": experience.redact(episode.get("episode_summary") or "")[:width],
        "source_excerpt": redacted[:width],
    }
    # S2 resolves the quote to an original span. Check its coordinates before
    # allowing the redacted text to support a correction, never as validation.
    start = reference.get("start")
    quote = None
    if (
        status == EXP_CANDIDATE
        and redacted
        and redacted.replace("[REDACTED:secret]", "").strip()
        and reference.get("message_id")
        and reference.get("source_path")
        and isinstance(start, int)
        and start >= 0
        and reference.get("end") == start + len(source_quote)
    ):
        quote = redacted
    message = {
        "chat_time": draft["chat_time"],
        "conversation_id": episode.get("conversation_id") or "",
    }
    if (seq := _message_seq(draft)) is not None:
        message["message_seq"] = seq
    replies = []
    pending = []
    unavailable = set()
    for candidate in candidates:
        edit = (draft.get("experience_actions") or {}).get(candidate.id)
        if edit and edit.get("preserve_draft"):
            # The original target still exists but changed before commit. Omit
            # this action so the shared draft is inserted once if no sibling wrote it.
            continue
        view, pinned = experience_history.addressed(
            candidate, redacted, (edit or {}).get("target_revision_id")
        )
        if view is None:
            logger.info(
                "Unresolved experience revision skipped draft=%s target=%s",
                draft["draft_id"],
                candidate.id,
            )
            continue
        if view is candidate:
            view, pinned = experience_history.as_of(candidate, message, pinned)
            if view is None:
                # An earlier draft without a predecessor must not overwrite a newer card.
                unavailable.add(candidate.id)
                if edit:
                    continue
                view = candidate
        if pinned:
            logger.info(
                "s4_experience_revision draft_id=%s target=%s revision=%s",
                draft["draft_id"],
                candidate.id,
                pinned,
            )
        if edit and (
            reply := reuse({**edit, "target_revision_id": pinned}, card, candidate, quote)
        ):
            logger.info(
                "s4_modify_reuse entry_type=experience draft_id=%s target=%s",
                draft["draft_id"],
                candidate.id,
            )
            replies.append(reply)
            continue
        context[candidate.id] = {
            "topics": topic_cards(topics, candidate.topic_ids),
            "revision_id": pinned or experience.revision_id(candidate),
        }
        if pinned:
            context[candidate.id]["pinned"] = True
        pending.append(view)
    if experience_prefilter_enabled():
        pending = _relevant_cards(hub, card, pending, context)
    # Language is only a writing instruction. Keep it out of the relevance judgment.
    if sample := draft.get("user_language_sample", episode.get("user_language_sample")):
        context[card.id]["user_language_sample"] = experience.redact(sample)[
            : config.USER_LANGUAGE_SAMPLE_CHARS
        ]
    retries = dict.fromkeys(draft.get("experience_actions", {}), draft["draft_id"])
    if pending or not replies:
        replies += _merge_replies(hub, card, pending, quote=quote, context=context, retries=retries)
    by_id = {c.id: c for c in candidates}
    operations: list[tuple[str, ExperienceCard | None, dict | None, str]] = []
    # A plain add reports a miss in one batch. An evidence veto requires a separate
    # card even if another batch matched. Keep all opposed targets for their sources.
    separate = False
    dropped = False
    blocked = ""
    for reply in replies:
        action = reply["action"]
        if action == "dropped":
            dropped = True
            continue
        if reply.get("target_id") in unavailable and action != EXP_ADD:
            logger.info(
                "Older experience action skipped draft=%s target=%s action=%s",
                draft["draft_id"],
                reply["target_id"],
                action,
            )
            continue
        target = by_id.get(reply.get("target_id"))
        if target is not None:
            target = experience_history.select(target, reply.get("target_revision_id"))
        if action == EXP_ADD and target is None:
            continue
        merged = reply["card"]
        if merged:
            merged = {
                key: experience.redact(val) for key, val in merged.items() if isinstance(val, str)
            }
        action, guard_reason = experience.guard(action, card, target, merged, quote=quote)
        if action == EXP_ADD and target is not None:
            # A blocked edit is not a claim that the target is wrong.
            blocked = guard_reason
            separate = True
            continue
        if target is not None:
            edit = actions[target.id] = operation(target, action, merged, reply)
            prior = draft.get("experience_actions", {}).get(target.id, {})
            edit["operation_id"] = prior.get("operation_id", target.id)
            if scope := reply.get("split_topics"):
                edit["split_topics"] = scope
        operations.append((action, target, merged, reply["reason"] or guard_reason))
    # A plain add is a miss in one batch only. An exhausted batch leaves
    # matching unresolved, so it cannot authorize inserting the original card.
    missed = not dropped and not operations and not draft.get("committed_entry_ids")
    if missed or (separate and not any(op[0] == "add_opposed" for op in operations)):
        operations.append((EXP_ADD, None, None, blocked))
    author = draft["authors"][0]
    evidence = {
        **message,
        "message_id": reference["message_id"],
        "content": redacted,
        "user_ids": _submitters(draft, reference["message_id"]),
        "role": "assistant" if draft.get("origin") == "delegated" else "user",
    }
    if draft.get("signal") == "agent_note" and signal == "none":
        # Based on the Agent's <experience_note> and not verified by a result: the evidence says
        # so. A test, build, review or member signal is stronger and stays the signal.
        evidence["signal"] = "agent_note"
    for edit in actions.values():
        # Only the in-flight commit needs the source. A retry reads the original draft.
        edit["input"] = {
            "id": card.id,
            "signal": signal,
            "validation": card.validation,
            "exp_status": status,
            "author": author,
            "conversation_id": episode.get("conversation_id") or "",
            "episode_id": episode["id"],
            "evidence": evidence,
            "topic_ids": [tid for tid in topic_ids if tid in topics],
        }
    scratch = _ExperienceSnapshot(candidates, evidence)
    legacy = Episode(
        id=episode["id"],
        space_id=episode["space_id"],
        topic_ids=topic_ids,
        conversation_id=episode.get("conversation_id") or "",
        messages=[
            Msg(
                id=reference["message_id"],
                role=ROLE_MEMBER,
                text=source_quote,
                chat_time=draft["chat_time"],
                user_id=author,
            ),
        ],
    )
    added = card.id in draft.get("committed_entry_ids", ())
    for action, target, merged, reason in operations:
        if action in (EXP_ADD, "add_opposed"):
            if added:
                if action == "add_opposed" and target is not None:
                    experience.record_opposition(scratch, legacy, card, target)
                continue
            added = True
        # A pending addition must not downgrade the evidence of a different target.
        incoming = deepcopy(card)
        if action == EXP_ADD and blocked:
            incoming.exp_status = EXP_CANDIDATE
        revision = actions[target.id].get("target_revision_id") if target else None
        scratch.apply(legacy, incoming, action, target, merged, reason, revision)
    # The new card, or every card this draft confirmed, updated or refuted, gains its citations.
    cited_ids = {
        card.id if action in (EXP_ADD, "add_opposed") else target.id
        for action, target, _merged, _reason in operations
        if action in (EXP_ADD, "add_opposed") or target is not None
    }
    changed = {}
    for key, updated in scratch.cards.items():
        if key not in scratch.modified:
            continue
        prior = rows.get(key, {})
        result = scratch.export(updated)
        result["topic_ids"] = list(prior.get("topic_ids", topic_ids))
        for field in ("row_version", "split_from", "manual_content"):
            if field in prior:
                result[field] = prior[field]
        cited = (
            draft.get("citations") or []
            if key in cited_ids and not actions.get(key, {}).get("target_revision_id")
            else []
        )
        if citations := list(dict.fromkeys([*(prior.get("citations") or []), *cited])):
            result["citations"] = citations
            locations = list(dict.fromkeys(updated.anchors))
            for anchor in cited_anchors(citations, *anchors):
                location = anchor.get("path") or anchor.get("qualified_name") or anchor.get("route")
                if location and location not in locations:
                    locations.append(location)
                if len(locations) >= experience.MAX_ANCHORS:
                    break
            result["card"]["anchors"] = locations[: experience.MAX_ANCHORS]
        keys = set(prior.get("anchor_keys") or []) | set(citation_keys(citations, *anchors))
        if keys:
            result["anchor_keys"] = sorted(keys)
        if key in actions:
            for name in ("citations", "anchor_keys"):
                if delta := sorted(set(result.get(name) or []) - set(prior.get(name) or [])):
                    actions[key]["input"][name] = delta
            if anchors_added := [
                a
                for a in result["card"].get("anchors", [])
                if a not in prior.get("card", {}).get("anchors", [])
            ]:
                actions[key]["input"]["anchors"] = anchors_added
        changed[key] = result
    return changed


def prepare_experiences(
    hub: ModelHub,
    assignments: list[dict],
    topics: dict[str, dict],
    recalled: dict[str, dict],
    *,
    mode: str,
    warnings: list[str],
    revised: dict[str, set[str]],
    topic_context: dict | None = None,
) -> dict[str, dict]:
    """One canonical row per entry, one write owner, and one ordered pass over drafts."""
    work = {}
    written = {}
    scopes: dict[str, list[str]] = {}
    hits: dict[str, dict[str, None]] = {}
    for assignment in assignments:
        tid = assignment["topic"]["id"]
        for ep in assignment["episodes"]:
            for draft in ep["drafts"]:
                if draft["kind"] != "experience" or draft.get("committed"):
                    continue
                did = draft["draft_id"]
                # Replayed or repaired drafts can bypass S2 review. Skip before a
                # missing witness can downgrade a failed attempt to a candidate.
                if (draft.get("card") or {}).get("status") == EXP_FAILED:
                    written[did] = {"kind": "experience", "episode_id": ep["id"], "entries": []}
                    continue
                work[did] = (ep, draft)
                scope = scopes.setdefault(did, [])
                if tid not in scope:
                    scope.append(tid)
                hits.setdefault(did, {}).update(
                    dict.fromkeys(assignment.get("recall", {}).get(did, ()))
                )
    if not work:
        return written
    snapshots = {**topics, **recalled}
    headers = {**(topic_context or {}), **snapshots}
    for assignment in assignments:
        if assignment.get("topicless"):
            headers.pop(assignment["topic"]["id"], None)
    rows, owners, positions = {}, {}, {}
    for tid, topic in snapshots.items():
        for index, item in enumerate(topic.get("experiences", [])):
            key = item["id"]
            owners.setdefault(key, tid)
            positions.setdefault(key, index)
            row = rows.setdefault(key, {**item, "topic_ids": list(item.get("topic_ids") or [])})
            members = row["topic_ids"]
            if tid not in members:
                members.append(tid)
    changed = {}
    new_ids = []
    for ep, draft in _ordered_drafts(work):
        did = draft["draft_id"]
        scope = scopes[did]
        # A retry must not replay an already committed action or lose an old target
        # because its rank changed. New in-memory cards are visible to later drafts.
        assigned = set(scope)
        if "retry_entry_ids" in draft:
            draft = resolve_retries(draft, rows)
            ids = draft["retry_entry_ids"]
        elif mode == "recall":
            # Earlier drafts have no DB rank yet. Count their newest shared rows
            # against the assigned budget only; keep the independent external hits.
            ranked = dict.fromkeys([*reversed(new_ids), *hits[did]])
            own = [k for k in ranked if k in rows and assigned.intersection(rows[k]["topic_ids"])]
            other = [
                k for k in hits[did] if k in rows and assigned.isdisjoint(rows[k]["topic_ids"])
            ]
            ids = own[:DEFAULT_LIMIT] + other[:DEFAULT_LIMIT]
        else:
            own = [k for k, row in rows.items() if assigned.intersection(row["topic_ids"])]
            ids = list(dict.fromkeys([*own, *hits[did]]))
        candidates = [
            _card_from(rows[k], ep, owners[k])
            for k in ids
            if k in rows and not experience_retired(rows[k])
        ]
        vanished = set(draft.get("required_entry_ids", ())) - {c.id for c in candidates}
        if vanished:
            logger.info(
                "Missing experience retry target draft=%s targets=%s", did, sorted(vanished)
            )
            if not candidates:
                written[did] = {
                    "kind": "experience",
                    "episode_id": ep["id"],
                    "entries": [],
                    "dropped": True,
                }
                continue
        actions = {}
        updates = _prepare_experience(
            hub,
            ep,
            draft,
            scope,
            rows,
            candidates,
            [ep, *(snapshots[t] for t in scope)],
            warnings,
            headers,
            actions,
        )
        receipts = sorted(updates)
        prepare_splits(actions, updates, rows, owners, snapshots, positions)
        for key, row in updates.items():
            if key not in rows:
                new_ids.append(key)
            owner = owners.setdefault(key, scope[0])
            if owner in recalled:
                revised.setdefault(owner, set()).add(ep["id"])
            rows[key] = changed[key] = row
        written[did] = {"kind": "experience", "episode_id": ep["id"], "entries": receipts}
        if actions:
            written[did]["experience_actions"] = actions
            written[did]["modifications"] = {
                k: edit["operation_id"]
                for k, edit in actions.items()
                if edit["action"] in MODIFICATIONS
            }
        if not updates and not draft.get("committed_entry_ids"):
            written[did]["dropped"] = True
    # Do not remove the unchanged copy from another Topic's diff: a removal is a DELETE.
    for key, row in changed.items():
        items = snapshots[owners[key]].setdefault("experiences", [])
        index = positions.get(key)
        if index is None:
            items.append(row)
        else:
            items[index] = row
    return written
