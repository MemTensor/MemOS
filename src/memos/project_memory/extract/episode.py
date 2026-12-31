"""Coordinate extraction across windows and entry types.

Decision and Timeline use independent windows. Experience shares full windows with
the summary. Each extractor has its own prompt, output fields and retry budget.
Checkpoint progress by window and type to avoid repeating successful calls.

Run each window's calls concurrently. Only carry and running_summary require windows
to run in order. Save successful drafts before handing failures back to the scheduler.
"""

from __future__ import annotations

import contextvars
import re

from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from memos.log import get_logger
from memos.project_memory import config
from memos.project_memory._experience_language import user_sample
from memos.project_memory._input_language import INPUT_PATTERNS
from memos.project_memory.add_evidence import (
    anchor_keys,
    collect_anchors,
    message_witnesses,
    timeline_order,
    unwitnessed_tokens,
)
from memos.project_memory.add_identity import MessageIndex
from memos.project_memory.add_limits import LIMITS, cut_at_sentence
from memos.project_memory.config import enabled_entry_types
from memos.project_memory.entry_checkpoint import digest
from memos.project_memory.judge import (
    ModelError,
    ModelHub,
    ModelOutputError,
    ModelRequestError,
    log_model_issue,
)
from memos.project_memory.types import time_key

from . import (
    decision,
    decision_review,
    experience,
    experience_review,
    gates,
    reading,
    summary,
    timeline,
    timeline_checks,
)
from .common import (
    _EXTRACTION_ATTEMPTS,
    _GREETING,
    _KINDS,
    _anchor_choices,
    _attachment_inputs,
    _bounded_input,
    _experience_window,
    _input_rows,
    _shorten,
    _verify_drafts,
    _windows,
    _witness_validations,
    copies_quote,
    experience_notes,
    jsonable,
)


logger = get_logger(__name__)


if TYPE_CHECKING:
    from collections.abc import Callable, Iterable


# The order entry types are asked for, and the order of the introspection prompt.
KINDS = {
    "decision": decision,
    "experience": experience,
    "timeline": timeline,
}
_KIND_ORDER = ("decision", "experience", "timeline")
_KIND_POSITION = {kind: index for index, kind in enumerate(_KIND_ORDER)}
# The summary and the enabled kinds of one window go out together: at most four model calls.
_MAX_WORKERS = config.EXTRACTION_WORKERS
_LIMITS = {
    "summary_limit": str(LIMITS.episode_summary),
    "decision_limit": str(LIMITS.decision),
    "timeline_limit": str(LIMITS.timeline),
    "experience_limit": str(LIMITS.experience),
}


def extraction_prompt(entry_types: Iterable[str] | None = None) -> str:
    """The prompts of the enabled kinds (plus the summary) as one text, for inspection.

    The calls themselves are separate: each kind sends only its own prompt.
    """
    enabled = enabled_entry_types(entry_types)
    parts = [summary.prompt(_LIMITS)]
    parts.extend(KINDS[kind].prompt(_LIMITS) for kind in _KIND_ORDER if kind in enabled)
    return "".join(parts)


def _summary_once(
    hub: ModelHub,
    model_inputs: dict[str, Any],
    corpus: str,
    carry: Any,
    error: dict | None,
) -> tuple[str, Any, dict | None]:
    """One summary call of a window; a bad summary is reported, not retried here."""
    prompt = summary.prompt(_LIMITS)
    inputs = summary.inputs_for_summary(model_inputs, error)
    try:
        output = hub.write(summary.SCOPE, prompt, inputs)
    except ModelOutputError:
        return "", carry, {"reason": "summary_invalid_json"}
    candidate = output.get("episode_summary") if isinstance(output, dict) else None
    if not isinstance(candidate, str):
        return (
            "",
            carry,
            {"reason": "summary_invalid_schema", "expected": "episode_summary string"},
        )
    candidate = cut_at_sentence(summary.without_ordinals(candidate), LIMITS.episode_summary)[0]
    if summary.copied_previous(candidate, model_inputs):
        return "", carry, {"reason": "summary_copied_previous"}
    if missing := unwitnessed_tokens(candidate, corpus):
        return (
            "",
            carry,
            {
                "reason": "summary_unwitnessed_tokens",
                "unwitnessed": sorted(missing)[: config.EXTRACTION_FEEDBACK_LIMIT],
            },
        )
    if candidate:
        return candidate, output.get("carry", carry), None
    return "", carry, {"reason": "summary_empty"}


def _repair_summary(
    hub: ModelHub,
    model_inputs: dict[str, Any],
    corpus: str,
    carry: Any,
    expect_content: bool,
    error: dict,
) -> tuple[str, Any, dict | None]:
    """Repair only the summary. The parallel first attempt already used one call."""
    for attempt in range(1, _EXTRACTION_ATTEMPTS):
        log_model_issue(
            summary.SCOPE, "validation", action="retry", field="episode_summary", attempt=attempt
        )
        candidate, new_carry, failure = _summary_once(hub, model_inputs, corpus, carry, error)
        if failure is None or (failure["reason"] == "summary_empty" and not expect_content):
            return candidate, new_carry, None
        error = failure
    log_model_issue(
        summary.SCOPE,
        "validation",
        action="skip",
        field="episode_summary",
        attempt=_EXTRACTION_ATTEMPTS,
    )
    return "", carry, error


def _regenerate_experiences(
    hub: ModelHub,
    prompt: str,
    inputs: dict,
    verify: dict,
    drafts: list[dict],
    rejected: list[dict],
    start: int,
) -> int:
    """Only a replacement grounded in the same source span can fill a rejected slot."""
    accepted = {d["draft_id"] for d in drafts}
    limit = config.EXTRACTION_FEEDBACK_LIMIT
    recovered = 0
    for offset in range(0, len(rejected), limit):
        batch = rejected[offset : offset + limit]
        for attempt in range(start, _EXTRACTION_ATTEMPTS):
            feedback = [
                {
                    "reason": note["reason"],
                    "message_id": note["message_id"],
                    "source_path": note["source_ref"]["source_path"],
                    "quote": _shorten(note["quote"], LIMITS.quote),
                    "unwitnessed": note["unwitnessed"][:limit],
                }
                for note in batch
            ]
            log_model_issue(
                experience.SCOPE,
                "validation",
                action="retry",
                field="drafts",
                attempt=attempt,
                count=len(batch),
            )
            try:
                reply = hub.write(
                    experience.SCOPE, prompt, {**inputs, "validation_errors": {"drafts": feedback}}
                )
            except ModelError as exc:
                log_model_issue(
                    experience.SCOPE, "regeneration", action="skip", error=exc, attempt=attempt + 1
                )
                continue
            raw = reply.get("drafts") if isinstance(reply, dict) else None
            if not isinstance(raw, list):
                continue
            # Only the feedback may have been shortened. Restore an exact, unique
            # echo before the usual source lookup and content checks. The input
            # window itself may still be complete, so never mark it as clipped.
            restored = []
            for item in raw:
                if not isinstance(item, dict):
                    continue
                originals = {
                    note["quote"]
                    for note, sent in zip(batch, feedback, strict=True)
                    if sent["quote"]
                    and item.get("message_id") == sent["message_id"]
                    and item.get("source_path", "/content") == sent["source_path"]
                    and item.get("quote") == sent["quote"]
                }
                if len(originals) > 1:
                    continue
                if originals:
                    original = originals.pop()
                    content = item.get("content")
                    if isinstance(content, str) and copies_quote(content, item["quote"]):
                        continue
                    item = {**item, "quote": original}
                restored.append(item)
            replacements, _ = _verify_drafts(restored, kinds=frozenset({experience.KIND}), **verify)
            for draft in replacements:
                if draft["draft_id"] in accepted or copies_quote(draft["content"], draft["quote"]):
                    continue
                for note in batch:
                    if draft["source_refs"][0] == note["source_ref"]:
                        drafts.append(draft)
                        accepted.add(draft["draft_id"])
                        note["reason"] = "experience_regenerated"
                        batch.remove(note)
                        recovered += 1
                        break
            if not batch:
                break
    return recovered


def _kind(
    hub: ModelHub,
    kind: str,
    model_inputs: dict[str, Any],
    verify: dict[str, Any],
) -> tuple[list[dict], list[dict], int]:
    """Process one window, with feedback only for Decision and Experience."""
    spec = KINDS[kind]
    prompt = spec.prompt(_LIMITS)
    if kind == timeline.KIND:
        languages = timeline_checks.language_samples(verify["messages"])
        samples = {
            row["id"]: languages[row["id"]]
            for row in model_inputs["episode"]
            if languages.get(row["id"])
        }
        # Timeline is a single pass. Preserve attribution and source spans, leaving
        # content selection to the prompt and duplicate suppression to retrieval.
        try:
            output = hub.write(spec.SCOPE, prompt, {**model_inputs, "language_samples": samples})
        except ModelOutputError as exc:
            log_model_issue(spec.SCOPE, "parse", action="skip", error=exc)
            return [], [{"kind": kind, "reason": "drafts_invalid_schema"}], 0
        raw = output.get("drafts") if isinstance(output, dict) else None
        if not isinstance(raw, list):
            log_model_issue(spec.SCOPE, "validation", action="skip", field="drafts")
            return [], [{"kind": kind, "reason": "drafts_invalid_schema"}], 0
        drafts, notes = _verify_drafts(
            raw,
            kinds=frozenset({kind}),
            timeline_window={r["id"]: r for r in model_inputs["episode"]},
            **verify,
        )
        notes = [note for note in notes if note["reason"] != "kind_mismatch"]
        if notes:
            log_model_issue(
                spec.SCOPE, "validation", action="skip", field="drafts", count=len(notes)
            )
        return drafts, notes, len(notes)
    visible_text = {
        row["id"]: row.get("content") or ""
        for row in [*model_inputs.get("prior", []), *model_inputs["episode"]]
        if row["role"] in _READING_ROLES
    }
    drafts: list[dict] = []
    notes: list[dict] = []
    dropped = 0
    failed = False
    schema_error = False
    for attempt in range(_EXTRACTION_ATTEMPTS):
        # Repair malformed output or rejected drafts. A valid empty array ends the lane.
        feedback = [
            {"reason": note["reason"], "message_id": note.get("message_id")}
            for note in notes
            if note["reason"] != "kind_mismatch"
        ][: config.EXTRACTION_FEEDBACK_LIMIT]
        errors: dict[str, Any] = {"drafts": feedback} if feedback else {}
        if schema_error:
            errors["schema"] = {
                "reason": "drafts_invalid_schema",
                "expected": "drafts array (use [] when empty)",
            }
        inputs = {**model_inputs, "validation_errors": errors} if errors else model_inputs
        output = hub.write(spec.SCOPE, prompt, inputs)
        raw = output.get("drafts")
        if not isinstance(raw, list):
            log_model_issue(
                spec.SCOPE,
                "validation",
                action="propagate" if attempt + 1 == _EXTRACTION_ATTEMPTS else "retry",
                field="drafts",
                attempt=attempt + 1,
            )
            if attempt + 1 == _EXTRACTION_ATTEMPTS:
                raise ModelError(f"Episode {kind} extraction requires drafts")
            schema_error = True
            continue
        schema_error = False
        if kind == decision.KIND:
            raw = decision.expand_rules(raw)
        drafts, notes = _verify_drafts(
            raw, kinds=frozenset({kind}), visible_text=visible_text, **verify
        )
        # Another type's draft is not this call's to repair: it neither counts as a drop here
        # nor is it fed back.
        foreign = sum(
            1
            for item in raw
            if isinstance(item, dict) and item.get("kind") in _KINDS and item["kind"] != kind
        )
        dropped = len(raw) - foreign - len(drafts)
        # Clause filtering happens before verification. A broken link is a
        # rejected draft, not an empty answer. Any surviving draft ends retries.
        clause_errors = output.get("clause_errors", []) if kind == decision.KIND else []
        notes.extend(clause_errors)
        dropped += len(clause_errors)
        # Decision reviews run after all windows finish, possibly from a checkpoint.
        # Carry forward the number of attempts already spent in this window.
        if kind == decision.KIND and attempt:
            for note in notes:
                if note["reason"] == "decision_quote_pending":
                    note["extraction_attempts"] = attempt + 1
        if kind == experience.KIND:
            rejected = [n for n in notes if n["reason"] == "unsupported_experience_content"]
            if rejected:
                dropped -= _regenerate_experiences(
                    hub,
                    prompt,
                    model_inputs,
                    {**verify, "visible_text": visible_text},
                    drafts,
                    rejected,
                    attempt + 1,
                )
                break
        # A non-decision is a final outcome, not a malformed extraction to repair.
        finished = (
            bool(drafts)
            or (not failed and not raw and not clause_errors)
            or (
                kind == decision.KIND
                and bool(notes)
                and all(
                    note["reason"] in {"decision_not_from_member", "not_a_decision_statement"}
                    for note in notes
                )
            )
        )
        if dropped > 0:
            log_model_issue(
                spec.SCOPE,
                "validation",
                action="skip" if finished or attempt + 1 == _EXTRACTION_ATTEMPTS else "retry",
                field="drafts",
                attempt=attempt + 1,
                count=dropped,
            )
        if finished:
            break
        # A clause-only correction may legitimately reclassify all rules as execution.
        failed = failed or bool(raw)
    # A draft of another kind was never this lane's candidate, so it is not a dropped draft
    # of this lane either: keep the reason out of the Episode's notes.
    return drafts, [note for note in notes if note["reason"] != "kind_mismatch"], dropped


def _kind_task(
    hub: ModelHub,
    kind: str,
    model_inputs: dict[str, Any],
    verify: dict[str, Any],
) -> tuple[list[dict], list[dict], int]:
    """Read only member and Agent statements for Decision and Timeline."""
    drafts, notes, dropped = _kind(hub, kind, _for_kind(model_inputs, kind), verify)
    return drafts, notes, dropped


# Reading the existing code is not a state change. Decision and timeline read the statements
# members and the Agent made; tool output stays evidence for experience, not a source of
# "progress" the Agent merely observed.
_READING_ROLES = frozenset({"user", "member", "assistant", "agent"})


def _for_kind(model_inputs: dict[str, Any], kind: str) -> dict[str, Any]:
    if kind not in ("decision", "timeline"):
        return model_inputs
    return {
        **model_inputs,
        "episode": [
            row for row in model_inputs.get("episode") or [] if row.get("role") in _READING_ROLES
        ],
        "prior": [
            row for row in model_inputs.get("prior") or [] if row.get("role") in _READING_ROLES
        ],
    }


def _ordered(drafts: list[dict], positions: dict[tuple[str, str], int]) -> list[dict]:
    """Concurrent tasks can share a kind. Restore window order, keeping ties stable."""

    def order(draft: dict) -> tuple:
        kind = draft["kind"]
        position = positions.get((kind, draft["source_refs"][0]["message_id"]), 0)
        return (
            _KIND_POSITION[kind],
            position,
            timeline_order(draft) if kind == timeline.KIND else (),
        )

    return sorted(drafts, key=order)


_CONFIRMATION = re.compile(INPUT_PATTERNS["confirmation"], re.I)


def _has_extra_evidence(rows: list[dict], *, has_context: bool = False) -> bool:
    """Never discard a window on the basis of a partial view."""
    return any(
        row.get("attachments")
        or row.get("tools")
        or row["role"] == "tool"
        or (
            has_context
            and row["role"] in ("user", "member")
            and _CONFIRMATION.fullmatch((row.get("content") or "").strip())
        )
        or len(row.get("content") or "") > gates.CHATTER_LIMIT
        for row in rows
    )


def extract_episode(
    hub: ModelHub,
    episode: dict,
    messages: list[dict],
    previous_messages: list[dict] | None = None,
    *,
    input_budget: int = config.RuntimeSettings.input_budget,
    experience_extra_budget: int = config.RuntimeSettings.experience_extra_budget,
    entry_types: Iterable[str] | None = None,
    checkpoint: dict[str, Any] | None = None,
    on_window: Callable[[dict[str, Any]], None] | None = None,
    last_attempt: bool = False,
) -> dict:
    """Extract drafts and retry failed evidence checks with model feedback.

    Only the enabled entry types (PROJECT_MEMORY_ENTRY_TYPES unless `entry_types` is given)
    are asked for. Each kind has its own request, schema and retry: a returned draft of the
    other types is not this call's business.

    A long Episode is processed in contiguous windows. Each window receives the `carry` left by
    the previous one — the unresolved items and explanations the next window still needs — and
    returns its own `carry`. No tool is called and no message is read back.

    `checkpoint` is the persisted `organize_result.extract` state of an interrupted run (plus
    the drafts already kept): completed windows are not asked again, and a window cut short
    resumes at the kind after the last one it finished. `on_window` receives the updated state
    after each kind so the caller can persist it.
    """
    saved = checkpoint or {}
    enabled = enabled_entry_types(entry_types)
    messages = [msg for msg in messages if msg["role"] != "system"]
    previous_messages = [msg for msg in previous_messages or [] if msg["role"] != "system"]
    index_map = MessageIndex(messages, previous_messages)
    messages, previous_messages = index_map.current, index_map.previous
    if (saved.get("reading") or {}).get("message_aliases", {}) != index_map.aliases:
        # A checkpoint with different window IDs cannot safely supply verified drafts.
        saved = {}
    anchors = episode.get("anchors")
    if not anchors or index_map.aliases:
        anchors = collect_anchors(messages, episode.get("resource_bindings"))
    result = {
        "episode_summary": "",
        "drafts": [],
        "anchors": anchors,
        "anchor_keys": anchor_keys(anchors),
        "extract_status": "skipped",
        "input_truncations": [],
        "draft_notes": [],
        "windows_done": 0,
        "carry": None,
    }
    # Use the same filtered attachments and tool names that extraction actually receives.
    agent_notes = experience_notes(messages) if "experience" in enabled else []
    current = _input_rows(messages, anchors, agent_notes)
    if not agent_notes and not any(
        row["content"].strip() or row.get("tools") or row.get("attachments") for row in current
    ):
        return index_map.restore(result)
    if all(_GREETING.fullmatch(row["content"]) for row in current) and not _has_extra_evidence(
        current, has_context=bool(previous_messages or episode.get("previous"))
    ):
        return index_map.restore(result)

    # Previous is linked by upload sequence. A completely newer Episode cannot
    # supply context, evidence or a running summary for a historical backfill.
    previous = episode.get("previous") or {}
    latest = max(time_key(m.get("chat_time")) for m in messages)
    previous_start = min(
        (time_key(m.get("chat_time")) for m in previous_messages),
        default=time_key(previous.get("first_chat_time")),
    )
    if latest != float("-inf") and previous_start > latest:
        previous_messages = []
        previous = {}

    prior = _input_rows(previous_messages, [])
    # S2 can run before its predecessor finishes. Prefer actual user words when available,
    # then the persisted sample for a run of Episodes containing only Agent or tool turns.
    sample = ""
    member_samples = {}
    if experience.KIND in enabled:
        eligible = [
            row
            for row in previous_messages
            if latest == float("-inf") or time_key(row.get("chat_time")) <= latest
        ]
        sample = user_sample(eligible)
        if not sample and len(eligible) == len(previous_messages):
            sample = (previous.get("user_language_sample") or "")[
                : config.USER_LANGUAGE_SAMPLE_CHARS
            ]
    windows = _windows(current, messages, input_budget)
    choices, aliases = (
        _anchor_choices(anchors) if enabled & {"decision", "experience"} else ([], {})
    )
    previous_summary = cut_at_sentence(
        str(previous.get("episode_summary") or ""),
        LIMITS.episode_summary,
    )[0]
    base_inputs: dict[str, Any] = {}
    if choices:
        base_inputs["anchors"] = choices
    if agent_notes:
        base_inputs["experience_notes"] = [
            {"id": note["id"], "message_id": note["message_id"], "text": note["text"]}
            for note in agent_notes
        ]
    sources = messages + previous_messages
    # S1 may split independent work within one conversation. Keep full history for
    # draft attribution, but exclude it from both summary input and numeric evidence.
    switched = (episode.get("boundary") or {}).get("continues_previous") is False
    evidence = messages if switched else sources
    corpus = "\n".join(
        [summary.without_ordinals(row.get("content") or "") for row in evidence]
        + [
            summary.without_ordinals(item["text"])
            for row in evidence
            for item in _attachment_inputs(row)
        ]
    )

    kinds = [kind for kind in _KIND_ORDER if kind in enabled]
    # A pre-upgrade checkpoint must finish on its original shared boundaries.
    legacy = "reading" not in saved and bool(saved.get("windows_done") or saved.get("window"))
    schedule = (
        {}
        if legacy
        else reading.schedule(kinds, windows, messages, previous_messages, input_budget)
    )
    version = None
    if on_window or saved.get("version"):
        # Hash the actual source rows and uncut window membership, never credentials or
        # transient job state. Bump the format when the checkpoint semantics change.
        models = {}
        if isinstance(hub, ModelHub):
            llm = getattr(hub.llm_backend, "llm", None)
            models["writer"] = getattr(getattr(llm, "config", None), "model_name_or_path", None)
            models["judges"] = {k: getattr(v, "model", None) for k, v in hub.jev_backends.items()}
            models["judge"] = getattr(hub.jev_backend, "model", None)
        version = digest(
            [
                2,  # Older checkpoints may contain quotes substituted for generated text.
                config.EXTRACTION_ATTEMPTS,
                episode.get("id"),
                episode.get("previous_episode_id"),
                episode.get("space_id"),
                sources,
                previous_summary,
                episode.get("episode_summary"),
                switched,
                anchors,
                index_map.aliases,
                input_budget,
                experience_extra_budget,
                kinds,
                LIMITS,
                extraction_prompt(kinds),
                decision_review.QUOTE_REVIEW if decision.KIND in enabled else None,
                summary.BATCH_BRIEFING,
                summary.WINDOW_BRIEFING,
                (experience_review.prompt(), sample) if experience.KIND in enabled else None,
                models,
                [[row["id"] for row in window] for window in windows],
                [
                    (end, task.key, [row["id"] for row in task.window.rows])
                    for end, tasks in schedule.items()
                    for task in tasks
                ],
            ]
        )
        if saved.get("version") and saved["version"] != version:
            saved = {}
        if saved.get("version") == version and saved.get("final"):
            # A vector retry already passed the final evidence checks and alias
            # restoration. Its drafts use original message IDs, not window IDs.
            return {**saved["final"], "drafts": saved["drafts"]}

    drafts: list[dict] = list(saved.get("drafts") or [])
    notes: list[dict] = list(saved.get("draft_notes") or [])
    dropped = int(saved.get("dropped_drafts") or 0)
    summary_text = str(saved.get("episode_summary") or "")
    carry: Any = saved.get("carry")
    truncations: list[str] = list(saved.get("input_truncations") or [])
    experience_cuts = dict(saved.get("experience_truncations") or {})
    done = int(saved.get("windows_done") or 0)
    partial = saved.get("window") or {}
    progress = saved.get("reading") or {}
    quiet = set(progress.get("quiet", []))
    clipped = {k: list(v) for k, v in progress.get("clipped", {}).items()}
    verify = {
        "episode": episode,
        "messages": messages,
        "previous_messages": previous_messages,
        "anchors": anchors,
        "agent_notes": agent_notes,
        "aliases": aliases,
        "truncations": experience_cuts,
    }

    def state() -> dict[str, Any]:
        return {
            "version": version,
            **(
                {}
                if legacy
                else {
                    "reading": {
                        "quiet": sorted(quiet),
                        "clipped": jsonable(clipped),
                        **({"message_aliases": index_map.aliases} if index_map.aliases else {}),
                    }
                }
            ),
            "windows_done": done,
            "carry": carry,
            "episode_summary": summary_text,
            "drafts": jsonable(drafts),
            "draft_notes": jsonable(notes),
            "input_truncations": list(truncations),
            "experience_truncations": experience_cuts.copy(),
            "dropped_drafts": dropped,
        }

    def save_window(
        index: int,
        window_drafts: list[dict],
        window_notes: list[dict],
        window_dropped: int,
        window_summary: str,
        window_carry: Any,
        finished: set[str],
        summary_done: bool,
    ) -> None:
        """Hand the window's progress to the caller; called after each kind and the summary."""
        if on_window is None:
            return
        on_window(
            {
                **state(),
                "window": {
                    "index": index,
                    "drafts": jsonable(window_drafts),
                    "notes": jsonable(window_notes),
                    "dropped": window_dropped,
                    "summary": window_summary,
                    "carry": window_carry,
                    "kinds": sorted(finished),
                    "summary_done": summary_done,
                },
            }
        )

    workers = min(len(kinds) + 1, _MAX_WORKERS)
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="pm-extract") as pool:
        for index, window in enumerate(windows, start=1):
            # Recompute even on checkpoint resume, before clipping, and never borrow from
            # a later window when earlier work was requested in a different language.
            if experience.KIND in enabled:
                for row in window:
                    if row["role"] in ("user", "member"):
                        sample = user_sample([row]) or sample
                        member_samples[row["id"]] = sample
            # An interrupted run resumes at the window after the last completed one; the window
            # it was in keeps the kinds and the summary it already finished.
            if index <= done:
                continue
            held = partial if partial.get("index") == index else {}
            window_drafts: list[dict] = list(held.get("drafts") or [])
            window_notes: list[dict] = list(held.get("notes") or [])
            window_dropped = int(held.get("dropped") or 0)
            window_summary = str(held.get("summary") or "")
            window_carry = held.get("carry", carry)
            finished = set(held.get("kinds") or [])
            summary_done = bool(held.get("summary_done"))

            window_prior = prior if index == 1 else []
            # Check before clipping: the independent reading windows can still use the file.
            check_chatter = not held and not _has_extra_evidence(
                window, has_context=bool(index > 1 or window_prior or previous_summary)
            )
            # A switched Episode has no summary history. Budget its own input before
            # the Experience window shares its allowance with the previous messages.
            summary_window = window
            if switched and window_prior:
                summary_window = deepcopy(window)
                _bounded_input([], summary_window, input_budget)
            originals: dict[str, dict[str, str]] = {}
            removed = _bounded_input(
                window_prior,
                window,
                input_budget,
                clipped=originals if experience.KIND in enabled else None,
            )
            for message_id in removed:
                if message_id not in truncations:
                    truncations.append(message_id)
            model_inputs = {**base_inputs, "prior": window_prior, "episode": window}
            if index == 1:
                model_inputs["previous_summary"] = previous_summary
            if len(windows) > 1:
                meta: dict[str, Any] = {"index": index, "total": len(windows)}
                if carry is not None:
                    meta["carry"] = carry
                model_inputs["window"] = meta
                if summary_text:
                    model_inputs["running_summary"] = summary_text

            # One existing chatter verdict per full window. A reading task may span
            # several such windows, or share its end window with another reading task.
            if check_chatter and not removed and gates.chatter(getattr(hub, "judge", None), window):
                quiet.add(index)
            jobs = []
            if index not in quiet:
                jobs.extend(
                    (kind, kind, model_inputs, verify)
                    for kind in kinds
                    if legacy or kind == experience.KIND
                )
            else:
                summary_done = True
            positions = {}
            for task in schedule.get(index, []):
                for row in task.window.rows:
                    positions[task.kind, row["id"]] = task.number
                if task.coverage <= quiet or task.key in finished:
                    continue
                inputs = task.inputs(choices, previous_summary)
                visible = {row["id"] for row in task.window.rows}
                lane = {**verify, "window_ids": visible, "truncations": None}
                previous_clips = clipped.get(task.kind, [])
                clipped[task.kind] = list(dict.fromkeys([*previous_clips, *task.window.clipped]))
                jobs.append((task.key, task.kind, inputs, lane))

            futures: dict[Any, str] = {}
            for key, kind, inputs, evidence in jobs:
                if key in finished:
                    continue
                if kind == experience.KIND:
                    experience_window, cuts = _experience_window(
                        window, originals, experience_extra_budget
                    )
                    experience_cuts.update(cuts)
                    inputs = {
                        **inputs,
                        "episode": experience_window,
                        "user_language_sample": sample,
                    }
                    evidence = {**evidence, "experience_window": experience_window}
                futures[
                    pool.submit(
                        contextvars.copy_context().run,
                        _kind_task,
                        hub,
                        kind,
                        inputs,
                        evidence,
                    )
                ] = key
            summary_inputs = model_inputs
            if switched and index == 1:
                summary_inputs = {
                    **model_inputs,
                    "episode": summary_window,
                    "prior": [],
                    "previous_summary": "",
                }
            # An empty summary is valid until another task supplies drafts. Preserve
            # the result across retries, and only repair it once the drafts are known.
            summary_error = None
            if summary_done and not window_summary and index not in quiet:
                summary_error = {"reason": "summary_empty"}
            if not summary_done:
                futures[
                    pool.submit(
                        contextvars.copy_context().run,
                        _summary_once,
                        hub,
                        summary_inputs,
                        corpus,
                        carry,
                        None,
                    )
                ] = "summary"

            failures: list[BaseException] = []
            for future in as_completed(futures):
                key = futures[future]
                try:
                    outcome = future.result()
                except Exception as exc:  # a kind that failed is re-asked by the retry
                    if key == "summary" and last_attempt and isinstance(exc, ModelRequestError):
                        summary_error = {"reason": "summary_request_failed"}
                    else:
                        failures.append(exc)
                    continue
                if key == "summary":
                    window_summary, window_carry, summary_error = outcome
                    summary_done = (
                        summary_error is None or summary_error["reason"] == "summary_empty"
                    )
                    continue
                kind_drafts, kind_notes, kind_dropped = outcome
                window_drafts.extend(kind_drafts)
                window_notes.extend(kind_notes)
                window_dropped += kind_dropped
                finished.add(key)
                window_drafts = _ordered(window_drafts, positions)
                save_window(
                    index,
                    window_drafts,
                    window_notes,
                    window_dropped,
                    window_summary,
                    window_carry,
                    finished,
                    summary_done,
                )
            if failures:
                # The kinds that finished keep their checkpoint; the stage retries this one.
                save_window(
                    index,
                    window_drafts,
                    window_notes,
                    window_dropped,
                    window_summary,
                    window_carry,
                    finished,
                    summary_done,
                )
                raise failures[0]

            if (
                summary_error
                and summary_error["reason"] == "summary_empty"
                and not (window_drafts or window_dropped)
            ):
                summary_error = None
            if summary_error and summary_error["reason"] != "summary_request_failed":
                try:
                    window_summary, window_carry, summary_error = _repair_summary(
                        hub,
                        summary_inputs,
                        corpus,
                        carry,
                        bool(window_drafts or window_dropped),
                        summary_error,
                    )
                except ModelRequestError:
                    if not last_attempt:
                        # As for the initial parallel call, keep the successful kinds.
                        save_window(
                            index,
                            window_drafts,
                            window_notes,
                            window_dropped,
                            "",
                            carry,
                            finished,
                            False,
                        )
                        raise
                    summary_error = {"reason": "summary_request_failed"}
            if summary_error:
                window_notes.append(
                    {
                        **summary_error,
                        "window": index,
                        **({"fallback": "running"} if summary_text else {}),
                    }
                )
            summary_done = True
            save_window(
                index,
                window_drafts,
                window_notes,
                window_dropped,
                window_summary,
                window_carry,
                finished,
                summary_done,
            )

            if window_summary:
                summary_text = window_summary
            if len(windows) > 1:
                carry = window_carry
            drafts.extend(window_drafts)
            notes.extend(window_notes)
            dropped += window_dropped
            done = index
            partial = {}
            save_window(
                index,
                window_drafts,
                window_notes,
                window_dropped,
                window_summary,
                window_carry,
                finished,
                summary_done,
            )

    if dropped:
        logger.warning(
            "Project Episode extraction dropped %d of %d drafts without valid evidence",
            dropped,
            dropped + len(drafts),
        )
    _witness_validations(drafts, messages, truncated=experience_cuts)
    if any(d["kind"] == experience.KIND for d in drafts):
        before_review = len(drafts)
        drafts = experience_review.review_drafts(
            hub,
            drafts,
            _input_rows(messages, anchors, agent_notes),
            notes,
            input_budget,
        )
        # S4 sees drafts without the conversation. Only store an override when
        # the source Turn used a different request from the Episode's last one.
        witnesses = message_witnesses(messages)
        dropped += before_review - len(drafts)
        for draft in drafts:
            if draft["kind"] == experience.KIND:
                member = witnesses[draft["source_refs"][0]["message_id"]]
                request = member_samples.get(str(member["message_id"]), "")
                if request != sample:
                    draft["user_language_sample"] = request
    before_review = len(drafts)
    drafts = decision_review.review_quotes(hub, drafts, notes, input_budget)
    dropped += before_review - len(drafts)
    # A verified draft and its source quotes remain usable without a summary.
    # Only a successful window or a summary already stored for this Episode can supply it.
    if drafts:
        source = "later_window"
        if not summary_text:
            summary_text, source = summary.recover(episode)
        for note in notes:
            if note["reason"].startswith("summary_"):
                note.setdefault("fallback", source)
    result.update(
        episode_summary=summary_text if drafts else "",
        drafts=drafts,
        dropped_drafts=dropped,
        draft_notes=notes,
        input_truncations=list(
            dict.fromkeys([*truncations, *(mid for ids in clipped.values() for mid in ids)])
        ),
        windows_done=len(windows),
        carry=carry,
    )
    if experience.KIND in enabled:
        result["user_language_sample"] = sample
    if drafts:
        result["extract_status"] = "drafted"
    return index_map.restore(result)
