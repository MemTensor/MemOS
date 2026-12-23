"""抽取的编排：Decision、Timeline 独立分窗，Experience 与摘要共用完整窗口。

三类条目各有自己的提示词、输出字段与补写轮次（`_EXTRACTION_ATTEMPTS`）：某一类被退回时只重问这一类，
另外两类已经通过的草稿不受影响。窗口的进度按「窗口 + 类型」记进 checkpoint，中断后不用重问。

一个窗口的摘要与每一类并发发出，各自独立重试；只有跨窗口的 `carry` / `running_summary` 让窗口之间
保持先后。某一路失败时，另外几路已完成的草稿先落 checkpoint，再抛给调度层重试。
"""

from __future__ import annotations

import contextvars
import re

from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import TYPE_CHECKING, Any

from memos.log import get_logger
from memos.project_memory._experience_language import episode_language
from memos.project_memory.add_evidence import (
    anchor_keys,
    collect_anchors,
    statement_key,
    timeline_order,
    unwitnessed_tokens,
)
from memos.project_memory.add_identity import MessageIndex
from memos.project_memory.add_limits import LIMITS, cut_at_sentence
from memos.project_memory.config import enabled_entry_types
from memos.project_memory.entry_checkpoint import digest
from memos.project_memory.judge import ModelError, ModelHub
from memos.project_memory.types import time_key

from . import (
    decision,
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
    _verify_drafts,
    _windows,
    _witness_validations,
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
_MAX_WORKERS = 4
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
    inputs = {**model_inputs, "validation_errors": {"summary": error}} if error else model_inputs
    output = hub.write(summary.SCOPE, prompt, inputs)
    candidate = output.get("episode_summary")
    if not isinstance(candidate, str):
        # A missing field is repaired with feedback like any other schema error; `_summary`
        # raises once the attempts are spent.
        return (
            "",
            carry,
            {"reason": "summary_invalid_schema", "expected": "episode_summary string"},
        )
    candidate = cut_at_sentence(candidate, LIMITS.episode_summary)[0]
    if missing := unwitnessed_tokens(candidate, corpus):
        return (
            "",
            carry,
            {
                "reason": "summary_unwitnessed_tokens",
                "unwitnessed": sorted(missing)[:8],
            },
        )
    if candidate:
        return candidate, output.get("carry", carry), None
    return "", carry, {"reason": "summary_empty"}


def _summary(
    hub: ModelHub,
    model_inputs: dict[str, Any],
    corpus: str,
    carry: Any,
    expect_content: bool,
    error: dict | None = None,
) -> tuple[str, Any, dict | None, bool]:
    """The window's summary and carry, retried while it states something no message states.

    An empty summary is only an error when the window produced drafts: a window of chatter
    keeps the Episode's summary empty instead of spending repairs on it. `error` is the failure
    of an attempt already made (the one sent in parallel with the kinds); it leaves that many
    fewer attempts to this call.
    """
    attempts = _EXTRACTION_ATTEMPTS if error is None else _EXTRACTION_ATTEMPTS - 1
    for _ in range(attempts):
        candidate, new_carry, failure = _summary_once(hub, model_inputs, corpus, carry, error)
        if failure is None:
            return candidate, new_carry, None, True
        if failure["reason"] == "summary_empty" and not expect_content:
            return "", carry, None, True
        error = failure
    if error is not None and error["reason"] == "summary_invalid_schema":
        raise ModelError("Episode summary requires episode_summary")
    return "", carry, error, True


def _kind(
    hub: ModelHub,
    kind: str,
    model_inputs: dict[str, Any],
    verify: dict[str, Any],
    experience_lang: str,
) -> tuple[list[dict], list[dict], int]:
    """One entry type of one window, retried on its own while everything was dropped."""
    spec = KINDS[kind]
    visible_text = {
        row["id"]: row.get("content") or ""
        for row in [*model_inputs.get("prior", []), *model_inputs["episode"]]
        if row["role"] in _READING_ROLES
    }
    prompt = (
        experience.prompt(_LIMITS, experience_lang)
        if kind == experience.KIND
        else spec.prompt(_LIMITS)
    )
    if kind == timeline.KIND:
        languages = timeline_checks.language_samples(verify["messages"])
        samples = {
            row["id"]: languages[row["id"]]
            for row in model_inputs["episode"]
            if languages.get(row["id"])
        }
        model_inputs = {**model_inputs, "language_samples": samples}
    drafts: list[dict] = []
    notes: list[dict] = []
    rejected: list[dict] = []
    dropped = 0
    failed = False
    schema_error = False
    for attempt in range(_EXTRACTION_ATTEMPTS):
        # Repair malformed output or rejected drafts. A valid empty array ends the lane.
        feedback = [
            {"reason": note["reason"], "message_id": note.get("message_id")}
            for note in notes
            if note["reason"] != "kind_mismatch"
        ][:8]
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
        if kind == timeline.KIND:
            drafts = _validate_timelines(drafts, notes)
        # Another type's draft is not this call's to repair: it neither counts as a drop here
        # nor is it fed back.
        foreign = sum(
            1
            for item in raw
            if isinstance(item, dict) and item.get("kind") in _KINDS and item["kind"] != kind
        )
        dropped = len(raw) - foreign - len(drafts)
        if kind == experience.KIND:
            # Keep terminal drops in the audit even if another draft needs repair.
            admission = [n for n in notes if n["reason"].startswith("admission_")]
            if admission:
                rejected.extend(admission)
                notes = [n for n in notes if not n["reason"].startswith("admission_")]
                dropped -= len(admission)
                if not dropped:
                    break
        if drafts or (not failed and not raw):
            break
        failed = True
    # A draft of another kind was never this lane's candidate, so it is not a dropped draft
    # of this lane either: keep the reason out of the Episode's notes.
    notes = [note for note in notes if note["reason"] != "kind_mismatch"]
    return drafts, rejected + notes, dropped + len(rejected)


def _kind_task(
    hub: ModelHub,
    kind: str,
    model_inputs: dict[str, Any],
    verify: dict[str, Any],
    experience_lang: str,
) -> tuple[list[dict], list[dict], int]:
    """Read only member and Agent statements for Decision and Timeline."""
    drafts, notes, dropped = _kind(
        hub, kind, _for_kind(model_inputs, kind), verify, experience_lang
    )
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

    def order(draft: dict) -> tuple[int, int]:
        kind = draft["kind"]
        return _KIND_POSITION[kind], positions.get((kind, draft["source_refs"][0]["message_id"]), 0)

    return sorted(drafts, key=order)


def _distinct_progress(drafts: list[dict], notes: list[dict]) -> list[dict]:
    """De-duplicate the complete Episode before repeated reports can qualify a new Topic."""
    decisions = {statement_key(d) for d in drafts if d["kind"] == "decision"}
    # Model output and concurrent window completion need not follow the sources.
    progress = iter(sorted((d for d in drafts if d["kind"] == "timeline"), key=timeline_order))
    previous = None
    kept = []
    for draft in drafts:
        if draft["kind"] == "timeline":
            draft = next(progress)
            key = statement_key(draft)
            if key in decisions or key == previous:
                notes.append(
                    {
                        "kind": "timeline",
                        "reason": "duplicate_statement",
                        "message_id": draft["source_refs"][0]["message_id"],
                        "content": draft["content"],
                    }
                )
                continue
            previous = key
        kept.append(draft)
    return kept


def _validate_timelines(drafts: list[dict], notes: list[dict]) -> list[dict]:
    """Check objective evidence inside the existing extraction retry loop."""
    kept = []
    for draft in drafts:
        reason = timeline_checks.invalid_content(draft)
        if reason:
            notes.append(
                {
                    "kind": draft["kind"],
                    "reason": reason,
                    "message_id": draft["source_refs"][0]["message_id"],
                    "quote": draft.get("quote"),
                    "content": draft.get("content"),
                }
            )
        else:
            kept.append(draft)
    return kept


def _experience_rejection(card: dict) -> str | None:
    for field in ("task", "problem", "apply_steps"):
        value = card.get(field)
        if not isinstance(value, str) or not value.strip():
            return f"invalid_{field}"
    if card.get("status") == "candidate":
        if "validation" not in card or card["validation"] is not None:
            return "invalid_validation"
        if card.get("signal") != "none":
            return "invalid_signal"
        return None
    if card.get("status") != "verified":
        return "invalid_status"
    validation = card.get("validation")
    if not isinstance(validation, str) or not validation.strip():
        return "invalid_validation"
    if card.get("signal") not in ("test", "build", "review", "user"):
        return "invalid_signal"
    if card.get("validation_witnessed") is not True:
        return "validation_unwitnessed"
    return None


def _record_experience_drop(draft: dict, reason: str, notes: list[dict]) -> None:
    notes.append(
        {
            "kind": draft["kind"],
            "reason": reason,
            "message_id": draft["source_refs"][0]["message_id"],
            "quote": draft.get("quote"),
            "content": draft.get("content"),
        }
    )


def _prefer_verified_feedback(
    drafts: list[dict], feedback_ids: dict[str, str], notes: list[dict]
) -> list[dict]:
    """Only a reviewed correction with the same method can supersede an earlier candidate."""
    verified: dict[str, list[dict]] = {}
    for draft in drafts:
        if mid := feedback_ids.get(draft["draft_id"]):
            verified.setdefault(mid, []).append(draft["card"])
    if not verified:
        return drafts
    kept = []
    fields = ("problem", "apply_conditions", "apply_steps")
    for draft in drafts:
        if draft["kind"] == experience.KIND and draft["card"]["status"] == "candidate":
            mid = draft["source_refs"][0]["message_id"]
            if any(
                all(card.get(key) == draft["card"].get(key) for key in fields)
                for card in verified.get(mid, ())
            ):
                _record_experience_drop(draft, "feedback_verified", notes)
                continue
        kept.append(draft)
    return kept


_CONFIRMATION = re.compile(
    r"(?:同意|收到|可以|确认|好[的]?|按这个[办做]?|就这样|yes|ok(?:ay)?|agreed|approved|go ahead)[!！。.?？\s]*",
    re.I,
)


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
    input_budget: int = 12000,
    experience_extra_budget: int = 2_048,
    entry_types: Iterable[str] | None = None,
    checkpoint: dict[str, Any] | None = None,
    on_window: Callable[[dict[str, Any]], None] | None = None,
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
    experience_lang = episode_language(current) if experience.KIND in enabled else "en"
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
    corpus = "\n".join(
        [row.get("content") or "" for row in sources]
        + [item["text"] for row in sources for item in _attachment_inputs(row)]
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
                1,
                episode.get("id"),
                episode.get("previous_episode_id"),
                episode.get("space_id"),
                sources,
                previous_summary,
                anchors,
                index_map.aliases,
                input_budget,
                experience_extra_budget,
                kinds,
                LIMITS,
                extraction_prompt(kinds),
                *(
                    [experience_review.prompt(experience_lang)]
                    if experience.KIND in enabled
                    else []
                ),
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

    # Experience evidence must follow the same Turn order as the writer, including late uploads.
    bindings = {
        name: dict(saved.get(f"experience_{name}") or {})
        for name in ("success_ids", "reply_ids", "feedback_ids")
    }
    if experience.KIND in enabled:
        ordered_ids = [row["id"] for window in windows for row in window]
        experience_positions = {mid: i for i, mid in enumerate(ordered_ids)}
        messages_by_id = {str(m["message_id"]): m for m in messages}
        ordered_messages = [messages_by_id[mid] for mid in ordered_ids]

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
            **{f"experience_{name}": ids.copy() for name, ids in bindings.items()},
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
            window_bindings: dict[str, dict[str, str]] = {name: {} for name in bindings}
            for key, kind, inputs, evidence in jobs:
                if key in finished:
                    continue
                if kind == experience.KIND:
                    evidence = {
                        **evidence,
                        "messages": ordered_messages,
                        "previous_messages": [],
                        "judge": getattr(hub, "judge", None),
                        "experience_positions": experience_positions,
                        "window_ids": {row["id"] for row in window},
                        **window_bindings,
                    }
                    experience_window, cuts = _experience_window(
                        window, originals, experience_extra_budget
                    )
                    evidence["experience_window"] = experience_window
                    experience_cuts.update(cuts)
                    inputs = {**inputs, "episode": experience_window}
                futures[
                    pool.submit(
                        contextvars.copy_context().run,
                        _kind_task,
                        hub,
                        kind,
                        inputs,
                        evidence,
                        experience_lang,
                    )
                ] = key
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
                        model_inputs,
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
                    failures.append(exc)
                    continue
                if key == "summary":
                    window_summary, window_carry, summary_error = outcome
                    summary_done = (
                        summary_error is None or summary_error["reason"] == "summary_empty"
                    )
                    continue
                kind_drafts, kind_notes, kind_dropped = outcome
                if key == experience.KIND:
                    for name, ids in window_bindings.items():
                        bindings[name].update(ids)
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

            if summary_error is not None and (
                summary_error["reason"] != "summary_empty" or window_drafts or window_dropped
            ):
                # The summary was sent before the drafts were known: an empty one is only a
                # failure when the window had something to summarise. The first failure is the
                # feedback of the repair, which uses the remaining attempts.
                window_summary, window_carry, summary_error, _ = _summary(
                    hub,
                    model_inputs,
                    corpus,
                    carry,
                    bool(window_drafts or window_dropped),
                    error=summary_error,
                )
            if summary_error:
                window_notes.append(summary_error)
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
    _witness_validations(
        [
            d
            for d in drafts
            if d["kind"] == experience.KIND and d["card"].get("status") == "verified"
        ],
        messages,
        getattr(hub, "judge", None),
        success_ids=bindings["success_ids"],
        truncated=experience_cuts,
    )
    eligible = []
    for draft in drafts:
        if draft["kind"] == "experience" and (reason := _experience_rejection(draft["card"])):
            _record_experience_drop(draft, reason, notes)
            dropped += 1
            continue
        eligible.append(draft)
    drafts = eligible
    if any(d["kind"] == experience.KIND for d in eligible):
        drafts = experience_review.review_drafts(
            hub,
            eligible,
            _input_rows(ordered_messages, anchors, agent_notes),
            notes,
            input_budget,
            experience_lang,
            success_ids=bindings["success_ids"],
            reply_ids=bindings["reply_ids"],
            sources=ordered_messages,
        )
        drafts = _prefer_verified_feedback(drafts, bindings["feedback_ids"], notes)
        dropped += len(eligible) - len(drafts)
    distinct = _distinct_progress(drafts, notes)
    dropped += len(drafts) - len(distinct)
    drafts = distinct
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
    if drafts:
        result["extract_status"] = "drafted"
    return index_map.restore(result)
