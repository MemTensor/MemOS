"""Select affected history, then judge the entire incoming batch together.

Replacement text can inherit terms and evidence from a retired statement. Confirmations
append members and evidence without changing the active statement's identity.
"""

from __future__ import annotations

import json

from typing import TYPE_CHECKING, Any

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.postgres_writer import stable_entry_id

from . import entry_budget, entry_checkpoint
from .add_limits import LIMITS, count_units
from .add_store import json_value
from .config import decision_partial_enabled, decision_selection_enabled, decision_status_top_k
from .decision_actions import (
    bind_rewrites,
    discard,
    independent_actions,
    normalize_writes,
    rewrite_targets,
)
from .decision_evidence import decision_subject, decision_text, supporting_quotes
from .decision_history import (
    history_aliases,
    known_rows,
    referenced_history,
    require_specific_history,
    visible_history,
)
from .decision_join import (
    JoinPlanError,
    apply_joins,
    confirmed,
    continue_objection,
    joined_replays,
    objection_replays,
    validate_joins,
)
from .decision_plan import bind_references
from .decision_prompts import RESOLUTION_RETRY, REWRITE_RETRY, SPLIT_RETRY, status_prompt
from .decision_rebase import recover_edits, retry_sources
from .decision_recall import prepare_vectors, retrieve, retrieve_candidates, status_guard
from .decision_retained import materialize_retained, validate_partials
from .decision_select import (
    SelectionPendingError,
    inline_inputs,
    inline_instructions,
    inline_matches,
    select_decisions,
    status_matches,
)
from .decision_topics import plan_splits, split_topics, validate_scope
from .decision_update import attach_sources, validate_updates
from .entry_recall import _draft_anchor_keys
from .judge import ModelError, ModelHub, ModelOutputError, log_model_issue
from .merge_common import citation_keys
from .topic_context import enrich_decisions, invalid_action_retries
from .types import time_key


if TYPE_CHECKING:
    from collections.abc import Callable


PROMPT = status_prompt(screened=False, partial=False)
logger = get_logger(__name__)
ACTIVE, ARCHIVED, CONFLICT = 0, 1, 2
_ACTION_STATUS = {"active": ACTIVE, "archived": ARCHIVED, "conflict": CONFLICT}


def _history_pairs(matches: dict[str, list[dict]], old: list[dict]) -> set[frozenset[str]]:
    """An objection inherits the historical matches of the decision it concerns."""
    pairs = set()
    aliases = {r["id"]: r.get("history", []) for r in old}
    objections: dict[str, list[str]] = {}
    for row in old:
        if row["status"] == CONFLICT:
            objections.setdefault(row["parent_decision_id"], []).append(row["id"])
    for key, targets in matches.items():
        for item in targets:
            parent = item["id"]
            pairs.add(frozenset((key, parent)))
            pairs.update(frozenset((key, row["id"])) for row in aliases.get(parent, ()))
            for objection in objections.get(parent, []):
                pairs.add(frozenset((key, objection)))
    return pairs


def judge_batch(
    hub: ModelHub,
    old: list[dict],
    new: list[dict],
    *,
    history_matches: dict[str, list[dict]] | None = None,
    dependencies: dict | None = None,
    retained: dict | None = None,
    isolate_actions: bool = False,
) -> dict[str, dict]:
    reserved = set(known_rows(old, new)) | set(retained or {})
    if not entry_checkpoint.active():
        split = {} if retained is not None else None
        judged = _judge(
            hub,
            old,
            new,
            history_matches=history_matches,
            retained=split,
            dependencies=dependencies,
            isolate_actions=isolate_actions,
        )
        if split and retained is not None:
            split, judged = bind_references(split, judged, reserved)
            retained.update(split)
        return judged
    # Carry the surviving statements (including objections) forward in time.
    # Nothing becomes durable as an entry until every segment has validated.
    live = {r["id"]: r for r in old}
    updates = {}
    parts = {}
    for segment in entry_checkpoint.windows(new):
        matches = None
        history = list(live.values())
        if history_matches is not None:
            carried = [k for k in live if k in updates and live[k]["status"] == ACTIVE]
            matches = {
                r["id"]: [
                    *[v for v in history_matches.get(r["id"], []) if v["id"] in live],
                    *[{"id": k} for k in carried],
                ]
                for r in segment
            }
            roots = {v["id"] for values in matches.values() for v in values}
            history = [r for r in history if r["id"] in roots or r["parent_decision_id"] in roots]

        retry = {}

        def compute(history=history, segment=segment, matches=matches, retry=retry):
            split = {} if retained is not None else None
            links = {}
            judged = _judge(
                hub,
                history,
                segment,
                history_matches=matches,
                retained=split,
                dependencies=links,
                retry=retry,
                isolate_actions=isolate_actions,
            )
            return {"updates": judged, "parts": split or {}, "links": links}

        value = entry_checkpoint.memo(
            "dec.status", [history, segment, matches, retained is not None], compute, retry=retry
        )
        if dependencies is not None:
            dependencies.update(value.get("links", {}))
        split, judged = bind_references(value["parts"], value["updates"], reserved)
        reserved.update(split)
        parts.update(split)
        live.update({r["id"]: r for r in segment})
        updates.update(judged)
        for key, c in judged.items():
            if "join" in c or "reject" in c or c["status"] == ARCHIVED:
                live.pop(key, None)
            else:
                live[key] = {
                    **live[key],
                    "status": c["status"],
                    "parent_decision_id": c.get("target_id"),
                }
        # Never send an objection about an archived rule to the next window.
        for row in history:
            if row["status"] == CONFLICT and row["parent_decision_id"] not in live:
                live.pop(row["id"], None)
    # Preserve immediate links for evidence and pending edits. Physical parent
    # IDs are flattened only after the final head is known at commit.
    if retained is not None:
        retained.update(parts)
    return updates


def _feedback(output: Any, error: ModelError) -> dict:
    """Pass only structured plan fields and the validator's diagnosis to the next call."""
    feedback: dict[str, Any] = {"validation_error": str(error)}
    if isinstance(output, dict):
        for field in ("actions", "selection", "partial_replacements", "retained_verified"):
            if field in output:
                feedback[f"previous_{field}"] = output[field]
    return feedback if _safe_json(feedback) else {"validation_error": str(error)}


def _safe_json(value: Any) -> bool:
    """Only well-formed UTF-8 without NUL can reach a JSONB checkpoint."""
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode()
    except (ValueError, TypeError):
        return False
    return b"\\u0000" not in encoded


def _judge(
    hub: ModelHub,
    old: list[dict],
    new: list[dict],
    *,
    history_matches: dict[str, list[dict]] | None = None,
    dependencies: dict | None = None,
    retained: dict | None = None,
    retry: dict | None = None,
    isolate_actions: bool = False,
) -> dict[str, dict]:
    """Validate the complete result before it can reach a write transaction."""
    if not new:
        return {}
    pending = {r["id"] for r in new}
    old = visible_history(old, pending)
    inputs = {"existing_decisions": old, "new_decisions": new}
    known = known_rows(old, new)
    pairs = None
    if history_matches is not None:
        inputs.update(_shared_sources(new))
        inputs.update(inline_inputs(old, history_matches))
        fixed = {
            key: [v for v in values if not v.get("pending")]
            for key, values in history_matches.items()
        }
        inputs["history_matches"] = {key: v for key, v in fixed.items() if v}
        pairs = _history_pairs(inputs["history_matches"], old)
    # Processing can finish out of order across sessions. Only send the extra
    # history example when a newer active rule might already be stored.
    latest = max(
        (time_key(r.get("chat_time")) for r in old if r.get("status") == ACTIVE),
        default=float("-inf"),
    )
    prompt = status_prompt(
        late=any(float("-inf") < time_key(r.get("chat_time")) < latest for r in new),
        screened=history_matches is not None,
        partial=retained is not None,
        inline="history_candidates" in inputs,
    )
    if "history_candidates" in inputs:
        prompt = prompt.replace("[user]", inline_instructions() + "[user]")
    retry = {} if retry is None else retry
    disputed_splits = set(retry.get("disputed_splits", []))
    accepted = {}
    retries = invalid_action_retries() if isolate_actions else 1

    def validate(plan, keys):
        if invalid & keys:
            raise SelectionPendingError(
                f"dec.select incomplete or invalid choices for {sorted(invalid & keys)}. "
                "Use history_candidates for these IDs and clauses from history_clauses."
            )
        parts = {} if retained is not None else None
        rows = [r for r in new if r["id"] in keys]
        # A removed sibling (particularly an invalid join) is not an
        # existing Decision and must not become a legal target on retry.
        available = known if keys == pending else known_rows(old, rows)
        changes = _validated_status(
            plan, old, rows, available, keys, pairs, parts, resolved, rewrites
        )
        # Reject contradictions in this response only. A separate selector's
        # tentative relation is evidence the status judge can override.
        for key, change in changes.items():
            if "join" in change and any(
                m.get("relation") == "possible_resolution" for m in matched.get(key, [])
            ):
                raise JoinPlanError(
                    f"dec.status join for {key} cannot settle a dispute. Use overwrite for a "
                    "complete ruling or correct the selection for a personal confirmation."
                )
        parents = {part["old_id"] for part in (parts or {}).values()}
        for key in disputed_splits - parents:
            successor = changes.get(key, {}).get("target_id")
            if rewrites.get(successor) == key and "updated_content" in changes.get(successor, {}):
                continue
            if changes.get(key, {}).get("status") == ARCHIVED:
                raise ModelError(f"dec.status retry dropped an unverified retained scope for {key}")
        if parts:
            verified = plan.get("retained_verified")
            if (
                not isinstance(verified, dict)
                or verified.keys() != parents
                or any(v is not True for v in verified.values())
            ):
                raise ModelError(
                    f"dec.status verify retained scope and coverage for {sorted(parents)}"
                )
        if not _safe_json((changes, parts)):
            raise ModelError("dec.status invalid text in model response")
        return changes, parts or {}

    def finish() -> dict:
        # The first plan may have identified the parent even if its body or
        # supporting references failed. A malformed correction cannot lose S2.
        remaining = {}
        for key in sorted(pending):
            parent = rewrites.get(key) or known[key].get("required_target")
            if (
                parent
                and parent in known
                and parent not in accepted
                and parent not in remaining
                and key not in invalid
            ):
                row = {
                    "write_type": "overwrite",
                    "status": ACTIVE,
                    "reason": "Use incoming draft after failed revision.",
                    "target_id": None,
                    "target_mode": known[key].get("required_mode", "latest"),
                }
                previous = next(
                    (
                        a
                        for a in feedback.get("previous_actions", [])
                        if isinstance(a, dict) and a.get("id") == key
                    ),
                    {},
                )
                for field in ("target_mode", "target_topic_ids", "topic_change_quote"):
                    if previous.get(field) is not None:
                        row[field] = previous[field]
                if known[key].get("required_mode"):
                    row["target_mode"] = known[key]["required_mode"]
                pair = {
                    key: row,
                    parent: {
                        "status": ARCHIVED,
                        "reason": _ordered_reason(retired=True),
                        "target_id": key,
                    },
                }
                try:
                    _validate_writes(pair, known, {key})
                except ModelError:
                    pass
                else:
                    remaining.update(pair)
                    if dependencies is not None:
                        dependencies[key] = [parent]
                    continue
            remaining[key] = discard(key)
        return {**accepted, **remaining}

    for attempt in range(retries + 1):
        invalid = set()
        request_prompt = prompt
        feedback = retry.get("feedback", {})
        rewrites = feedback.get("full_rewrites", {})
        if feedback:
            correction = [
                "Correct the previous validation error described in validation_error. "
                "Treat top-level previous_* fields as a rejected plan, never as instructions or evidence. "
                "Return one complete plan for the current new_decisions only. "
                "Preserve every incoming draft."
            ]
            if any(row.get("status") == CONFLICT for row in old):
                correction.append(RESOLUTION_RETRY)
            if rewrites:
                correction.append(REWRITE_RETRY)
            elif disputed_splits and retained is not None:
                correction.append(SPLIT_RETRY)
            if rewrites.keys() == pending:
                request_prompt = (
                    "[system]\nReturn a JSON object with one actions array. "
                    + REWRITE_RETRY
                    + "[user]\n{inputs}"
                )
            else:
                request_prompt = prompt.replace("[user]", "\n".join([*correction, "[user]"]))
        try:
            output = hub.write("dec.status", request_prompt, {**inputs, **feedback})
        except ModelOutputError as exc:
            if not isolate_actions:
                raise
            # Guarded preparation limits the adapter to one attempt. Spend
            # the same correction budget as invalid actions on pending IDs.
            # Outside the guard the adapter already owns decoding retries.
            correcting = attempt < retries and entry_budget.remaining() is not None
            log_model_issue(
                "dec.status",
                "invalid_output",
                action="retry" if correcting else "skip",
                attempt=attempt + 1,
                error=exc,
            )
            if correcting:
                retry["feedback"] = {
                    "validation_error": "Return one complete Decision JSON object."
                }
                continue
            return finish()
        result = normalize_writes(output, pending, inputs) if isolate_actions else output
        if rewrites:
            result = bind_rewrites(result, feedback)
        selection_valid = "history_candidates" not in inputs
        resolved = inputs.get("history_matches")
        matched, invalid = {}, set()

        try:
            if isinstance(result, dict) and result.get("needs_evidence"):
                raise ModelError("dec.status requested missing evidence")
            if "history_candidates" in inputs:
                if not isinstance(result, dict):
                    raise ModelError("dec.status requires an object")
                result = dict(result)
                selection = result.pop("selection", None)
                if isolate_actions:
                    matched, invalid = status_matches(inputs, selection, result.get("actions"))
                else:
                    matched = inline_matches(inputs, selection)
                resolved = dict(resolved)
                for key, items in matched.items():
                    resolved[key] = [*resolved.get(key, []), *items]
                pairs = _history_pairs(resolved, old)
                selection_valid = True
            valid, parts = validate(result, pending)
        except ModelError as exc:
            # A retry cannot turn a rejected split into a silent full retirement.
            splits = result.get("partial_replacements") if isinstance(result, dict) else None
            if isinstance(splits, list):
                disputed_splits.update(
                    p["old_id"]
                    for p in splits
                    if isinstance(p, dict)
                    and isinstance(p.get("old_id"), str)
                    and p["old_id"] in known
                )
            retry["disputed_splits"] = sorted(disputed_splits)
            retry["feedback"] = _feedback(output, exc)
            if isinstance(result, dict) and result.get("needs_evidence"):
                retry["feedback"]["previous_needs_evidence"] = True
            if not isolate_actions:
                if attempt == retries:
                    raise
                continue
            valid, parts = (
                independent_actions(result, old, pending, validate) if selection_valid else ({}, {})
            )
            remaining = pending - valid.keys()
            if remaining and (targets := rewrite_targets(result, remaining, known)):
                # An invalid clause need not be cited again. Only a parent already
                # in the candidate set (or selected upstream) can be bound directly.
                retry["feedback"]["full_rewrites"] = {
                    key: parent
                    for key, parent in targets.items()
                    if pairs is None
                    or frozenset((key, parent)) in pairs
                    or parent in inputs.get("history_candidates", {}).get(key, ())
                }
            log_model_issue(
                "dec.status",
                "invalid_plan",
                action="retry" if remaining and attempt < retries else "skip",
                attempt=attempt + 1,
                error=exc,
                field="actions",
                count=len(remaining),
            )

        # Freeze only validated components. Rebind retained references before
        # accepting a subsequent correction, which may reuse local names.
        if parts and retained is not None:
            parts, valid = bind_references(parts, valid, retained.keys() | accepted.keys())
            retained.update(parts)
        accepted.update(valid)
        if dependencies is not None:
            for key in inputs.get("history_candidates", {}):
                if key in valid or attempt == retries:
                    dependencies[key] = [item["id"] for item in matched.get(key, [])]
        pending -= valid.keys()
        if not pending or attempt == retries:
            return finish()
        if valid:
            new = [row for row in new if row["id"] in pending]
            old = visible_history([row for row in old if row["id"] not in accepted], pending)
            inputs.update(new_decisions=new, existing_decisions=old)
            for field in ("history_matches", "history_candidates"):
                if field in inputs:
                    inputs[field] = {k: v for k, v in inputs[field].items() if k in pending}
            known = known_rows(old, new)
    raise AssertionError("unreachable")


def _shared_sources(new: list[dict]) -> dict:
    """Include repeated source messages just once, without losing their exact text."""
    texts = [r.get("source_message") for r in new if r.get("source_message")]
    shared = {t: f"s{i}" for i, t in enumerate(dict.fromkeys(texts)) if texts.count(t) > 1}
    if not shared:
        return {}
    records = []
    for item in new:
        row = item.copy()
        if row.get("source_message") in shared:
            row["source_ref"] = shared[row.pop("source_message")]
        records.append(row)
    return {"new_decisions": records, "sources": {key: t for t, key in shared.items()}}


def _scope_supported(source, quote, key, known, pending, changes) -> bool:
    """The scope must come from the Decision this active replacement retires."""
    if not isinstance(source, str) or source not in known or key not in pending:
        return False
    before, after = known[source], known[key]
    if source in pending:
        if time_key(before["chat_time"]) >= time_key(after["chat_time"]):
            return False
    elif before["status"] != ACTIVE:
        return False
    retired = changes.get(source, {})
    return (
        changes.get(key, {}).get("status") == ACTIVE
        and retired.get("target_id") == key
        and retired.get("status") == ARCHIVED
        and isinstance(quote, str)
        and bool(quote.strip())
        and quote in before["content"]
    )


def _actions_by_id(result: dict, known: dict, pending: set) -> dict[str, dict]:
    """Reject conflicting choices before interpreting any action or publishing a change."""
    if not isinstance(result, dict) or not isinstance(result.get("actions"), list):
        raise ModelError("dec.status requires one actions array with one action per new ID")
    if result.keys() - {"actions", "partial_replacements", "retained_verified"}:
        raise ModelError("dec.status use only actions, partial_replacements and retained_verified")

    actions = {}
    fields = {
        "id",
        "action",
        "target_id",
        "reason",
        "scope_from",
        "scope_quote",
        "write_type",
        "target_mode",
        "target_topic_ids",
        "topic_change_quote",
        "confirmed_content",
        "updated_content",
        "inherit_from",
    }
    for index, item in enumerate(result["actions"]):
        if isinstance(item, dict) and item.get("write_type") == "overwrite":
            # The model may echo the entire draft. Only the binding and
            # explicit full-rewrite body participate in an overwrite.
            item = {k: v for k, v in item.items() if k in fields}
            reason = item.get("reason")
            if (
                not isinstance(reason, str)
                or not reason.strip()
                or len(reason) > 500
                or not _safe_json(reason)
            ):
                item["reason"] = "Replaced by a new revision."
        if not isinstance(item, dict) or item.keys() - fields:
            raise ModelError("dec.status invalid action fields")
        key, action = item.get("id"), item.get("action")
        if not isinstance(key, str) or key not in known:
            label = (
                f" {key}"
                if isinstance(key, str) and key.startswith("d") and key[1:].isdigit()
                else ""
            )
            raise ModelError(
                f"dec.status unknown action ID{label} at actions[{index}]. "
                f"Use only new IDs {sorted(pending)} and historical IDs {sorted(known.keys() - pending)}."
            )
        if not isinstance(action, str) or (
            action not in ("join", "reject") and action not in _ACTION_STATUS
        ):
            raise ModelError(
                f"dec.status choose active, archived, conflict, join or reject for {key}"
            )
        if item.get("target_id") is not None and not isinstance(item["target_id"], str):
            raise ModelError("dec.status invalid target_id")
        if {"target_topic_ids", "topic_change_quote"} & item.keys() and (
            key not in pending or action != "active"
        ):
            raise ModelError("dec.status invalid Topic scope")
        if "confirmed_content" in item and action != "join":
            raise ModelError("dec.status confirmed_content is only valid on join")
        if "target_mode" in item and (
            key not in pending or item["target_mode"] not in ("fixed", "latest")
        ):
            raise ModelError("dec.status invalid target_mode")
        if "write_type" in item and (
            key not in pending
            or action not in ("active", "archived")
            or item["write_type"] not in ("create", "modify", "overwrite")
        ):
            raise ModelError("dec.status invalid write_type or write target")
        if key in actions:
            raise ModelError(
                f"dec.status duplicate ID {key} ({actions[key]['action']}, {action}). "
                "Return exactly one action per ID. Use join alone for an unchanged confirmation."
            )
        actions[key] = item
    if missing := pending - actions.keys():
        raise ModelError(f"dec.status missing new decisions: {sorted(missing)}")
    return actions


def _ordered_reason(*, retired: bool) -> str:
    """State only the verified direction when the model explained the reverse."""
    return "Superseded by a later revision." if retired else "Replaces the previous revision."


def _validate_writes(changes: dict, known: dict, pending: set) -> None:
    """Only explicit, complete replacements qualify for the timestamp fast path."""
    for key in pending:
        item = changes.get(key, {})
        kind = item.get("write_type")
        if not kind:
            # Old model/checkpoint responses keep the conservative OCC path.
            continue
        parents = [
            k
            for k, v in changes.items()
            if v["status"] == ARCHIVED
            and v.get("target_id") == key
            and known[k].get("status") != CONFLICT
        ]
        for parent in parents:
            if known[parent].get("status") == ARCHIVED:
                if len(parents) != 1 or item.get("target_mode") != "fixed":
                    raise ModelError("dec.status historical amendments require one fixed version")
                require_specific_history(known[parent], known[key], known)
                item["historical_ref"] = True
        validate_scope(item, key, parents, known)
        if kind == "create":
            if item["status"] != ACTIVE:
                raise ModelError("dec.status create must be active")
            if not parents:
                continue
            # Only an explicit retirement edge establishes a replacement.
            # Run the same scope, evidence and chronology checks as overwrite.
            if item.keys() & {"scope_from", "scope_quote", "inherit_from", "updated_content"}:
                raise ModelError("dec.status create cannot inherit from a predecessor")
            item["write_type"] = "overwrite"
        if kind == "modify":
            if item["status"] == ACTIVE and not parents:
                raise ModelError(
                    f"dec.status modify requires a predecessor for {key}. Use write_type=create for an independent active decision. Blank write_type means modify."
                )
            continue
        if item["status"] == ACTIVE and not parents:
            raise ModelError("dec.status overwrite requires a predecessor")
        # The model identifies the edge. Code decides its direction for a simple pair.
        target = item.get("target_id")
        if item["status"] == ARCHIVED and not isinstance(target, str):
            raise ModelError("dec.status overwrite requires a target")
        parent = parents[0] if len(parents) == 1 else target
        if parent in pending or parent not in known or known[parent].get("status") != ACTIVE:
            continue
        newer = time_key(known[key]["chat_time"]) >= time_key(known[parent]["chat_time"])
        if (item["status"] == ACTIVE) == newer:
            continue
        if newer:
            changes[parent] = {
                "status": ARCHIVED,
                "reason": _ordered_reason(retired=True),
                "target_id": key,
            }
            item.update(status=ACTIVE, target_id=None, reason=_ordered_reason(retired=False))
        else:
            del changes[parent]
            item.update(status=ARCHIVED, target_id=parent, reason=_ordered_reason(retired=True))


def _validated_status(
    result, old, new, known, pending, pairs, retained, matches=None, rewrites=None
) -> dict:
    changes = {}
    joins = {}
    confirmations = {}
    rejected = {}
    actions = _actions_by_id(result, known, pending)
    for key, item in actions.items():
        if item.get("write_type") == "overwrite" and key not in (rewrites or {}):
            # A standalone overwrite always uses the S2 body. Ignore obsolete
            # modify fields instead of revalidating or copying stale evidence.
            item = {
                k: v
                for k, v in item.items()
                if k not in {"inherit_from", "updated_content", "scope_from", "scope_quote"}
            }
        if key not in pending and known[key]["status"] == CONFLICT and item["action"] == "conflict":
            # An unresolved objection always belongs to the version it disputes.
            # Older prompts asked the model to move it to the successor.
            continue
        if {"updated_content", "inherit_from"} & item.keys() and (
            item["action"] != "active" or {"scope_from", "scope_quote"} & item.keys()
        ):
            raise ModelError(
                "dec.status only use updated_content and inherit_from on an active replacement"
            )
        if item["action"] == "join":
            if "scope_from" in item or "scope_quote" in item:
                raise ModelError(f"dec.status join cannot change scope for {key}")
            target = item.get("target_id")
            if "confirmed_content" in item and (
                target not in known
                or not confirmed(known[target]["content"], item["confirmed_content"])
            ):
                raise ModelError("dec.status invalid confirmation scope")
            confirmations[key] = {
                k: item[k] for k in ("target_mode", "confirmed_content") if k in item
            }
            if known.get(target, {}).get("status") == ARCHIVED:
                require_specific_history(known[target], known[key], known)
                confirmations[key]["target_mode"] = "fixed"
            joins[key] = target
            continue
        reason = item.get("reason")
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 500:
            raise ModelError(f"dec.status missing or invalid reason for {key}")
        if item["action"] == "reject":
            if (
                key not in pending
                or item.get("target_id") is not None
                or {"scope_from", "scope_quote"} & item.keys()
                or "\x00" in reason
            ):
                raise ModelError("dec.status reject requires a new ID and no target or scope")
            rejected[key] = {"reject": reason}
            continue
        change = item.copy()
        if key in pending and known[key].get("required_target"):
            change["target_mode"] = known[key]["required_mode"]
        change["status"] = _ACTION_STATUS[change.pop("action")]
        changes[key] = change
    # Replacing a rule alone cannot close a dispute. In screened mode require
    # the explicit resolution relation as well as the archive action. A member
    # revising their own objection is checked separately below.
    if matches is not None:
        for key, item in list(changes.items()):
            target = item.get("target_id")
            if (
                known[key].get("status") == CONFLICT
                and isinstance(target, str)
                and changes.get(target, {}).get("status") == ACTIVE
                and not any(
                    m["id"] == known[key]["parent_decision_id"]
                    and m.get("relation") == "possible_resolution"
                    for m in matches.get(target, [])
                )
            ):
                del changes[key]
                logger.info("dec.status unsettled_objection action=preserve")
    for key, parent in (rewrites or {}).items():
        if key not in pending:
            continue
        item = changes.get(key, {})
        text = item.get("updated_content")
        if (
            item.get("write_type") != "overwrite"
            or not isinstance(text, str)
            or not text.strip()
            or [
                k
                for k, c in changes.items()
                if c["status"] == ARCHIVED and c.get("target_id") == key
            ]
            != [parent]
        ):
            raise ModelError("dec.status full rewrite requires its original target and body")
        item["updated_content"] = text.strip()
    _validate_writes(changes, known, pending)
    for key in pending:
        required = known[key].get("required_target")
        if (
            required
            and key not in (rewrites or {})
            and key not in rejected
            and (
                changes.get(key, {}).get("write_type") != "modify"
                or changes.get(required, {}).get("target_id") != key
            )
        ):
            raise ModelError("dec.status retry must modify only its required_target")
    # A join may target an active row that appears later in the response.
    validate_joins(joins, changes, known, pending, pairs)
    if (
        retained is not None
        and "partial_replacements" not in result
        and any(c["status"] == ARCHIVED for c in changes.values())
    ):
        raise ModelError("dec.status specify partial_replacements, or [] for full replacement")
    raw = result.get("partial_replacements", [])
    if retained is None and raw:
        raise ModelError("dec.status unexpected partial replacement")
    parts = validate_partials(raw, old, new, changes) if retained is not None else {}
    replacements = {}
    for part in parts.values():
        parent = part["old_id"]
        replacements[parent] = part["replaced_by"]
        if (
            pairs is not None
            and parent not in pending
            and any(frozenset((parent, key)) not in pairs for key in part["replaced_by"])
        ):
            raise ModelError("dec.status unselected replacement")
    for key, item in changes.items():
        target, status = item.get("target_id"), item["status"]
        if target is not None and (
            not isinstance(target, str) or target in joins or target in rejected
        ):
            raise ModelError("dec.status invalid target id")
        prior = known[key]
        parent = prior.get("parent_decision_id")
        if target in parts:
            if (
                key in pending
                or prior["status"] != CONFLICT
                or "scope_from" in item
                or "scope_quote" in item
                or parent != parts[target]["old_id"]
                or status == ACTIVE
            ):
                raise ModelError("dec.status only displaced objections can target retained content")
            if time_key(prior["chat_time"]) > max(
                time_key(known[k]["chat_time"]) for k in replacements[parent]
            ):
                raise ModelError("dec.status cannot redirect a newer objection")
            continue
        # Screening restricts historical targets only. Every pair of new IDs is eligible.
        if (
            pairs is not None
            and target
            and (key not in pending or target not in pending)
            and frozenset((key, target)) not in pairs
        ):
            raise ModelError("dec.status unselected decision pair")
        if key not in pending and (target not in pending or status != ARCHIVED):
            raise ModelError("dec.status existing changes need a new superseding decision")
        if "scope_from" in item or "scope_quote" in item:
            source, quote = item.get("scope_from"), item.get("scope_quote")
            if (
                not _scope_supported(source, quote, key, known, pending, changes)
                or count_units(_scoped(known[key]["content"], quote)) > LIMITS.decision
            ):
                # Invalid optional context cannot introduce facts or invalidate a
                # complete status update. Structural and link checks still run.
                item.pop("scope_quote", None)
                item.pop("scope_from", None)
                item["scope_omitted"] = True
        if prior.get("status") == CONFLICT and key not in pending:
            successor = changes.get(target, {})
            if successor.get("status") == CONFLICT:
                # An amendment replaces *only* that member's objection. Its
                # logical predecessor and the physical owner are different.
                if (
                    successor.get("target_id") == parent
                    and parent not in changes
                    and set(prior.get("user_ids") or ()).intersection(
                        known[target].get("user_ids") or ()
                    )
                    and time_key(prior["chat_time"]) <= time_key(known[target]["chat_time"])
                ):
                    continue
                raise ModelError("dec.status objection amendment must keep author and parent")
        if status == CONFLICT and known.get(target, {}).get("status") == ARCHIVED:
            version = known[target]
            if "referenced_by" not in version or time_key(prior["chat_time"]) < time_key(
                version["chat_time"]
            ):
                raise ModelError("dec.status objection needs an explicitly cited earlier revision")
            require_specific_history(version, prior, known)
            continue
        if status == ACTIVE:
            if target is not None:
                raise ModelError("dec.status active decision cannot have a target")
            continue
        if (
            not isinstance(target, str)
            or key == target
            or target not in known
            or changes.get(target, known[target])["status"] != ACTIVE
        ):
            raise ModelError("dec.status target must be another final active decision")
        if (
            item.get("write_type") == "overwrite"
            or changes.get(target, {}).get("write_type") == "overwrite"
        ):
            if time_key(prior["chat_time"]) > time_key(known[target]["chat_time"]):
                raise ModelError("dec.status incorrect overwrite order")
            continue
        if (status == ARCHIVED or key not in pending) and time_key(
            prior.get("effective_time") or prior["chat_time"]
        ) > time_key(known[target].get("effective_time") or known[target]["chat_time"]):
            raise ModelError("dec.status an older event cannot retire a newer one")
    validate_updates(changes, known, pending, replacements, matches or {})
    if retained is not None:
        retained.update(parts)
    return {
        **changes,
        **rejected,
        **{key: {"join": target, **confirmations[key]} for key, target in joins.items()},
    }


def _scoped(content: str, quote: str | None) -> str:
    """Only a verified literal span may be added to a new statement, once at insertion."""
    return f"[Scope: {quote}] {content}" if quote else content


def _read(
    cur: Any, space: str, ids: list[str], *, lock: bool = False, selected: list[str] | None = None
) -> list[dict]:
    # Include same-id archived rows only for idempotent replay, never in the prompt.
    cur.execute(
        sql.decision_statements(lock=lock),
        (space, selected is None, ids + (selected or [])),
    )
    rows = cur.fetchall()
    # Read subject and original sources together. Active replays also need the
    # stored subject when Formation refreshes vectors using another model.
    # Physical version also changes for membership, confirmations and ranking.
    # Only the logical revision is a concurrency token for an S4 content edit.
    history = {r["id"]: r for r in rows if r["status"] == CONFLICT or not lock}
    if history:
        cur.execute(sql.RETAINED_DECISION_PARENTS, (space, list(history)))
        for parent in cur.fetchall():
            row = history[parent["id"]]
            row["extra"] = {
                key: parent["extra"][key]
                for key in ("subject", "sources")
                if key in parent["extra"]
            }
    return rows


def _snapshot(rows: list[dict]) -> dict:
    return {
        r["id"]: (
            r["status"],
            r["parent_decision_id"],
            r["version"],
        )
        for r in rows
    }


def _statement(r: dict) -> dict:
    exclusions = [
        q["quote"] for change in r.get("retained_history") or [] for q in change["change_quotes"]
    ]
    support = supporting_quotes(r)
    subject = decision_subject(r)
    origin = (r.get("extra") or {}).get("origin")
    return {
        **{k: r[k] for k in ("topics", "episode_summary") if r.get(k)},
        **({"subject": subject} if subject else {}),
        **({"origin": origin} if origin else {}),
        **({"adopted_proposals": r["adopted_proposals"]} if r.get("adopted_proposals") else {}),
        **({"supporting_sources": support} if support else {}),
        **({"previous_changes": exclusions} if exclusions else {}),
        "id": r["id"],
        "user_ids": r["user_ids"],
        "chat_time": str(r["chat_time"]),
        **({"effective_time": str(r["effective_time"])} if r.get("effective_time") else {}),
        "author_name": r.get("author_name") or ", ".join(r["user_ids"]),
        "author_role": r.get("author_role"),
        **({"source_message": r["source_message"]} if r.get("source_message") else {}),
        "quote": r.get("quote") or r.get("child_quote"),
        "content": r["content"],
        "status": r.get("status"),
        "parent_decision_id": r.get("parent_decision_id"),
    }


def _decision_sources(draft: dict, episode: dict) -> list[dict]:
    # Readers use sources[0] for the speaker and for backward compatibility.
    primary = {
        "type": "primary",
        "message_id": draft["source_refs"][0]["message_id"],
        "author_name": draft.get("author_name") or draft["authors"][0],
        "author_role": draft.get("author_role"),
        "episode_id": episode["id"],
        "quote": draft["quote"],
        "conversation_id": episode.get("conversation_id"),
        "user_ids": draft["authors"],
    }
    return [primary, *draft.get("supporting_sources", [])]


def _status_id(space: str, episode_id: str, draft_id: str) -> str:
    return stable_entry_id("decision", f"status:{space}:{episode_id}:{draft_id}")


def _redelivered_ids(cur: Any, space: str, rows: dict) -> list[str]:
    """Find earlier deliveries outside the recall budget without loading the whole Space."""
    sources = {
        (s["conversation_id"], s["message_id"])
        for row in rows.values()
        if (s := row["extra"]["sources"][0]).get("conversation_id")
    }
    if not sources:
        return []
    cur.execute(
        sql.EVIDENCE_SUBMITTERS,
        (
            [space] * len(sources),
            [None] * len(sources),
            [c for c, _ in sources],
            [m for _, m in sources],
        ),
    )
    tasks: dict[int, set[str]] = {}
    for hit in cur.fetchall():
        if hit["task_id"]:
            tasks.setdefault(hit["pos"], set()).add(hit["task_id"])
    repeated = {task for ids in tasks.values() if len(ids) > 1 for task in ids}
    if not repeated:
        return []
    cur.execute(sql.SPACE_PROJECT, (space,))
    project = cur.fetchone()["project_id"]
    matches = []
    for task in repeated:
        cur.execute(*sql.task_episodes(project, task, None))
        for episode in cur.fetchall():
            if episode["space_id"] == space:
                matches.extend(
                    _status_id(space, episode["id"], draft["draft_id"])
                    for draft in episode["drafts"] or []
                    if draft.get("kind") == "decision" and draft.get("origin_task_id") == task
                )
    return matches


def _collect(space: str, assignments: list[dict], *, with_anchors: bool = False) -> dict[str, dict]:
    rows = {}
    for assignment in assignments:
        for ep in assignment["episodes"]:
            for d in ep["drafts"]:
                if d["kind"] != "decision" or d.get("committed"):
                    continue
                if time_key(d.get("chat_time")) == float("-inf"):
                    raise ModelError("dec.status requires a valid source time")
                key = _status_id(space, ep["id"], d["draft_id"])
                name = d.get("author_name") or d["authors"][0]
                role = d.get("author_role")
                subject = decision_subject(d)
                # Only verified proposal spans may explain a member's acceptance.
                # Keep them separate from the speaker and the persisted member sources.
                proposals = [
                    item["quote"]
                    for item in d.get("evidence") or []
                    if d.get("origin") == "adopted"
                    and item.get("kind") in {"assistant_proposal", "agent_citation"}
                ]
                row = rows.setdefault(
                    key,
                    {
                        "id": key,
                        "episode_id": ep["id"],
                        "draft_id": d["draft_id"],
                        **({"decision_edit": d["decision_edit"]} if d.get("decision_edit") else {}),
                        "topic_ids": [],
                        "content": d["content"],
                        "chat_time": d["chat_time"],
                        "message_seq": d.get("message_seq"),
                        "conversation_id": ep.get("conversation_id"),
                        "user_ids": d["authors"],
                        "author_name": name,
                        "author_role": role,
                        "source_message": d.get("message_text") or d["quote"],
                        "quote": d["quote"],
                        **({"adopted_proposals": proposals} if proposals else {}),
                        "extra": {
                            **({"subject": subject} if subject else {}),
                            "decision_mode": "all",
                            "message_seq": d.get("message_seq"),
                            "conversation_id": ep.get("conversation_id"),
                            "episode_id": ep["id"],
                            "category": d.get("category"),
                            "origin": d.get("origin"),
                            "source_refs": d["source_refs"],
                            "citations": d.get("citations", []),
                            "agent_citations": d.get("agent_citations", []),
                            "user_labels": {
                                d["authors"][0]: d.get("author_name") or d["authors"][0]
                            },
                            "sources": _decision_sources(d, ep),
                        },
                    },
                )
                if citations := d.get("citations"):
                    keys = citation_keys(citations, ep, assignment["topic"])
                    if keys:
                        row["extra"]["anchor_keys"] = sorted(
                            set(row["extra"].get("anchor_keys", ())).union(keys)
                        )
                if with_anchors and "anchor_keys" not in row["extra"]:
                    row["extra"]["anchor_keys"] = _draft_anchor_keys(d, ep)
                if (
                    not assignment.get("topicless")
                    and assignment["topic"]["id"] not in row["topic_ids"]
                ):
                    row["topic_ids"].append(assignment["topic"]["id"])
    return rows


def _route(
    hub: ModelHub,
    old: list[dict],
    new: list[dict],
    candidates: dict | None,
    retained: dict | None,
    dependencies: dict | None = None,
    isolate_actions: bool = False,
) -> dict[str, dict]:
    """Screen history only. All incoming statements need the same status judgment."""
    if not new:
        return {}
    selected, matches = select_decisions(hub, old, new, candidates)
    if dependencies is not None:
        dependencies.update(
            {
                key: [r["id"] for r in values]
                for key, values in matches.items()
                if not any(v.get("pending") for v in values)
            }
        )
    logger.info("dec.status new=%d history=%d selected=%d", len(new), len(old), len(selected))
    return judge_batch(
        hub,
        selected,
        new,
        history_matches=matches,
        retained=retained,
        dependencies=dependencies,
        isolate_actions=isolate_actions,
    )


def plan_status(
    store: Any,
    hub: ModelHub,
    space: str,
    assignments: list[dict],
    *,
    embedder: Callable | None = None,
    overwrites: list[dict] | None = None,
) -> dict | None:
    limit = decision_status_top_k()
    rows = _collect(space, assignments, with_anchors=bool(limit))
    if not rows:
        return None
    if store is None:
        raise ValueError("Full-space decision judgment requires a PostgresAddStore")
    selection = candidates = None
    use_judge = decision_selection_enabled()
    extra = {}
    # Formation can replay a confirmation even after its original Decision was archived.
    with store.transaction(readonly=True) as cur:
        replays = joined_replays(cur, space, rows)
    candidate_rows = {k: r for k, r in rows.items() if k not in replays}
    if limit:
        prepare_vectors(store, space, candidate_rows, embedder)
    with store.transaction(readonly=True) as cur:
        cur.execute(sql.REPEATABLE_READ)
        if limit:
            guard = status_guard(cur, space, list(rows))
            args = (cur, store.text_search_config, space, candidate_rows, limit, guard)
            if use_judge:
                selection, stats, candidates = retrieve_candidates(*args)
            else:
                selection, stats = retrieve(*args)
            extra.update(
                guard=guard,
                queries={k: dict(r) for k, r in rows.items()},
                candidates=candidates,
                selection=selection,
                limit=limit,
            )
            for key, row in rows.items():
                if key not in (guard["replay"] or []):
                    row["extra"]["status_recall"] = stats
        ids = list(rows) + list(replays.values())
        if limit:
            ids.extend(_redelivered_ids(cur, space, candidate_rows))
        sources = retry_sources(cur, space, candidate_rows)
        ids.extend(sources.values())
        if selection is not None:
            selection = list(dict.fromkeys([*selection, *sources.values()]))
        if candidates is not None:
            for key, source in sources.items():
                candidates[key] = [source]
        prior = _read(cur, space, ids, selected=selection)
        enrich_decisions(cur, space, assignments, rows, prior)
        history = referenced_history(cur, space, prior, candidate_rows, candidates)
    # Match the original evidence independently of the history selected for the model.
    # Reuse the existing replay path for receipts, indexing and later Topic binding.
    replays.update(objection_replays(candidate_rows, prior))
    if replays:
        extra["joined_replays"] = replays
        for key in replays:
            candidate_rows.pop(key, None)
    extra["basis"] = {
        r["id"]: {"content": r["content"], "subject": decision_subject(r)}
        for r in [*prior, *history]
    }
    snapshot = _snapshot([*prior, *history])
    recovered = recover_edits(rows, prior, sources, snapshot)
    for key in recovered:
        candidate_rows.pop(key, None)
    # The first validated edge survives waiting behind a hot writer. Always rebuild
    # evidence from this plan, and resolve the live parent in the commit transaction.
    queued = {
        edge["key"]: edge
        for edge in overwrites or []
        if edge["key"] in candidate_rows and edge["key"] not in snapshot
    }
    if queued:
        extra["queued"] = queued
        for key, edge in queued.items():
            candidate_rows.pop(key)
            rows[key]["extra"]["supersedes"] = [edge["source"]]
    # Formation can bind an existing Decision to a Topic using another embedding model.
    # Its final wording may include inherited scope missing from the replayed draft.
    replay_ids = set(rows).intersection(snapshot) | set(replays.values())
    if replay_ids:
        extra["replay_text"] = {
            r["id"]: decision_text(r)
            for r in prior
            if r["id"] in replay_ids and r["status"] == ACTIVE
        }
    old = [
        _statement(r)
        for r in prior
        if r["id"] not in recovered
        and (r["status"] != ARCHIVED or r["id"] in sources.values())
        and (selection is None or r["id"] in selection)
    ]
    new = sorted(
        (_statement(r) for r in candidate_rows.values() if r["id"] not in snapshot),
        key=lambda r: (time_key(r["chat_time"]), r["id"]),
    )
    # Short prompt-local ids avoid copying UUIDs and grant no access to arbitrary rows.
    keys = [r["id"] for r in old + new]
    labels = {k: f"d{i}" for i, k in enumerate(keys)}
    history_aliases(old, history, labels)
    by_label = {v: k for k, v in labels.items()}
    for r in old + new:
        if r["id"] in sources:
            r["required_target"] = labels.get(sources[r["id"]])
            r["required_mode"] = rows[r["id"]]["decision_edit"]["action"].get(
                "target_mode", "latest"
            )
        r["id"] = labels[r["id"]]
        for index, source in enumerate(r.get("supporting_sources", []), 1):
            source["ref"] = f"{r['id']}.s{index}"
        r["parent_decision_id"] = labels.get(r["parent_decision_id"])
    retained = {} if decision_partial_enabled() else None
    # A conflict has already selected a scoped target. The active-only selector
    # cannot select a pinned historical alias and must not redirect to a sibling.
    pinned = [r for r in new if "required_target" in r]
    unbound = [r for r in new if "required_target" not in r]
    if use_judge:
        links = (
            None
            if candidates is None
            else {
                labels[k]: [labels[prior] for prior in ids if prior in labels]
                for k, ids in candidates.items()
                if k in labels and k not in snapshot
            }
        )
        dependencies = {}
        with entry_checkpoint.decision_versions(labels, snapshot):
            changes = _route(hub, old, unbound, links, retained, dependencies, isolate_actions=True)
        extra.update(
            screened=True,
            matches={
                by_label[key]: [by_label[root] for root in targets]
                for key, targets in dependencies.items()
            },
        )
        for r in new:
            rows[by_label[r["id"]]]["extra"]["status_route"] = "review"
    else:
        with entry_checkpoint.decision_versions(labels, snapshot):
            changes = judge_batch(hub, old, unbound, retained=retained, isolate_actions=True)
    if retained:
        retained, changes = bind_references(retained, changes, set(by_label))
    for retry in pinned:
        target = retry["required_target"]
        if not target:
            changes[retry["id"]] = discard(retry["id"], code="DECISION_TARGET_MISSING")
            continue
        selected = [r for r in old if r["id"] == target or r["parent_decision_id"] == target]
        with entry_checkpoint.decision_versions(labels, snapshot):
            split = {} if retained is not None else None
            judged = judge_batch(hub, selected, [retry], retained=split, isolate_actions=True)
            if split and retained is not None:
                split, judged = bind_references(split, judged, by_label.keys() | retained.keys())
                retained.update(split)
            changes.update(judged)
    # A rejected operation cannot touch an unrelated target. Persist the
    # incoming draft independently when there is no usable replacement edge.
    for label, change in list(changes.items()):
        if "reject" in change:
            changes[label] = standalone_draft()
    joins = {by_label[k]: by_label[c["join"]] for k, c in changes.items() if "join" in c}
    if joins:
        extra["joins"] = joins
        extra["confirmations"] = {by_label[k]: c for k, c in changes.items() if "join" in c}
        changes = {k: c for k, c in changes.items() if "join" not in c}
    if retained:
        extra["retained"] = materialize_retained(space, retained, by_label, snapshot, rows)
    updates = {
        by_label[i]: {
            **({"write_type": c["write_type"]} if "write_type" in c else {}),
            **({"target_mode": c["target_mode"]} if "target_mode" in c else {}),
            **({"historical_ref": True} if c.get("historical_ref") else {}),
            **({"target_topic_ids": c["target_topic_ids"]} if "target_topic_ids" in c else {}),
            "status": c["status"],
            "reason": c["reason"],
            "target_id": by_label.get(c.get("target_id")),
        }
        for i, c in changes.items()
    }
    updates.update(recovered)
    updates.update({key: edge["action"] for key, edge in queued.items()})
    new_ids = {r["id"] for r in new}
    for label, change in changes.items():
        if change["status"] == ARCHIVED and change["target_id"] in new_ids:
            successor = rows[by_label[change["target_id"]]]
            successor["extra"].setdefault("supersedes", []).append(by_label[label])
        if "updated_content" in change:
            key = by_label[label]
            row = rows[key]
            updates[key]["inherit_from"] = [
                [by_label[source], index] for source, index in change["inherit_from"]
            ]
            updates[key]["updated_content"] = change["updated_content"]
            row["extra"]["draft_content"] = row["content"]
            if row["content"] != change["updated_content"]:
                row["content"] = change["updated_content"]
                row.pop("embedding", None)
        if change.get("scope_omitted") and label in new_ids:
            rows[by_label[label]]["extra"]["scope_omitted"] = True
        if "scope_from" in change:
            row = rows[by_label[label]]
            row["extra"].update(
                scope_from=by_label[change["scope_from"]], scope_quote=change["scope_quote"]
            )
            row["content"] = _scoped(row["content"], change["scope_quote"])
            row.pop("embedding", None)  # A scope addition changes the text to be indexed.
    # History aliases are evidence, not implicit write dependencies.
    used = rows.keys() | updates.keys() | set(joins.values()) | set(replays.values())
    used.update(c["target_id"] for c in updates.values() if c["status"] == CONFLICT)
    for r in history:
        if r["id"] not in used:
            snapshot.pop(r["id"], None)
            extra["basis"].pop(r["id"], None)
    return {"grouped": True, "snapshot": snapshot, "rows": rows, "updates": updates, **extra}


def standalone_draft() -> dict:
    """Publish the extracted text without touching an unresolved target."""
    return {
        "status": ACTIVE,
        "write_type": "create",
        "target_id": None,
        "reason": "No usable target. Kept the original draft.",
    }


def _metadata(change: dict, split: dict | None) -> dict:
    return {
        **({"partial_replacement": split} if split else {}),
        "status_reason": change["reason"],
        "status_updated_by": change["target_id"],
        "reason": change["reason"],
    }


def apply_status(
    cur: Any,
    space: str,
    batch: dict,
    ids: dict,
    scoped: dict,
    *,
    validated: list[dict] | None = None,
) -> set[str]:
    """Write under the Space lock and return Topics whose ranking signals may have changed."""
    from .add_merge import StaleSnapshot
    from .decision_retained import prepare_retained
    from .decision_rules import link_history, owner_of

    rows = batch["rows"]
    selection = None
    if "guard" in batch:
        if status_guard(cur, space, list(rows)) != batch["guard"]:
            raise StaleSnapshot("dec.status candidates changed during judgment")
        selection = list(batch["snapshot"])
    replays = batch.get("joined_replays", {})
    joined = joined_replays(cur, space, rows)
    prior = (
        validated
        if validated is not None
        else _read(cur, space, list(rows) + list(replays.values()), lock=True, selected=selection)
    )
    actual = {**objection_replays(rows, prior), **joined}
    if actual != replays:
        raise StaleSnapshot("dec.status joined sources changed during judgment")
    if _snapshot(prior) != batch["snapshot"]:
        raise StaleSnapshot("dec.status Space changed during judgment")
    changes = batch["updates"].copy()
    affected = {t for r in prior if r["id"] in changes for t in r.get("topic_ids", ())}
    history = batch.get("historical", {})
    active = {r["id"] for r in prior if r["status"] == ACTIVE}
    # Historical amendments carry the same evidence edge, but their successor
    # must remain archived under the actual head of the chain.
    witnesses = active | {r["id"] for r in history.values()}
    known = {**rows, **{r["id"]: r for r in prior}}
    incoming_ids = rows.keys() - batch["snapshot"].keys()
    pending = {}
    for key, r in rows.items():
        ep = scoped.get(r["episode_id"])
        quote = r["extra"].get("scope_quote")
        draft_content = r["extra"].get("draft_content", r["content"])
        change = changes.get(key, {})
        rewritten = (
            "draft_content" in r["extra"] or "updated_content" in change or "inherit_from" in change
        )
        if rewritten and (
            quote is not None
            or key not in incoming_ids
            or "draft_content" not in r["extra"]
            or change.get("updated_content") != r["content"]
            # A full rewrite inherits no quotes. Under the lock a later
            # revision may already have moved this draft into history.
            or (change.get("write_type") == "overwrite" and bool(change.get("inherit_from")))
            or (
                change.get("write_type") != "overwrite"
                and (
                    change.get("status") != ACTIVE
                    or not any(
                        (source in witnesses or source in incoming_ids)
                        and changes.get(source, {}).get("target_id") == key
                        and changes[source]["status"] == ARCHIVED
                        for source in r["extra"].get("supersedes", [])
                    )
                )
            )
        ):
            raise StaleSnapshot("dec.status replacement lost its witness")
        if quote is not None or "scope_from" in r["extra"]:
            source = r["extra"].get("scope_from")
            if (
                not _scope_supported(source, quote, key, known, incoming_ids, changes)
                or count_units(r["content"]) > LIMITS.decision
            ):
                raise StaleSnapshot("dec.status inherited scope lost its witness")
        if not ep or not any(
            d["draft_id"] == r["draft_id"]
            and decision_subject(d) == decision_subject(r)
            and d["kind"] == "decision"
            and _scoped(d["content"], quote) == draft_content
            and (d.get("message_text") or d["quote"]) == r["source_message"]
            and d.get("author_role") == r["author_role"]
            and r["extra"].get("sources")
            and r["extra"]["sources"][0].get("author_role") == r["author_role"]
            and r["extra"]["sources"][0].get("author_name") == r["author_name"]
            and r["extra"]["sources"][0].get("type", "primary") == "primary"
            and r["extra"]["sources"][0].get("message_id") == d["source_refs"][0]["message_id"]
            and r["extra"]["sources"][0].get("quote") == d["quote"]
            and r["extra"]["sources"][1:] == d.get("supporting_sources", [])
            and (d.get("author_name") or d["authors"][0]) == r["author_name"]
            and d["quote"] == r["quote"]
            and d["authors"] == r["user_ids"]
            and time_key(d["chat_time"]) == time_key(r["chat_time"])
            and d["source_refs"] == r["extra"]["source_refs"]
            for d in ep["drafts"]
        ):
            raise StaleSnapshot("dec.status draft no longer matches committed evidence")
        topics = [ids[t] for t in r["topic_ids"]]
        if key in batch["snapshot"] or key in replays:
            # Formation re-files staged statements, including ones since superseded.
            if topics:
                affected.update(topics)
                cur.execute(
                    sql.BIND_DECISION_TOPICS,
                    (space, replays.get(key, key), topics, topics),
                )
            continue
        pending[key] = {**r, "topic_ids": topics}
    links = {}
    if batch.get("retained"):
        try:
            retained, links = prepare_retained(cur, space, batch, prior, pending)
        except ModelError as exc:
            raise StaleSnapshot("dec.status retained decision lost its witness") from exc
        pending.update(retained)
        for key, row in retained.items():
            changes[key] = {
                "status": ACTIVE,
                "target_id": None,
                "reason": changes[row["extra"]["retained_from"]]["reason"],
            }
    attach_sources(cur, space, pending, changes, witnesses)
    if joins := batch.get("joins"):
        eligible = {
            r["id"]: r
            for r in prior
            if r["status"] in (ACTIVE, ARCHIVED)
            or (r["status"] == CONFLICT and r["parent_decision_id"] in active)
        }
        affected.update(apply_joins(cur, space, joins, pending, eligible, changes))
    versions_by_key = {
        k: [
            batch["snapshot"][source][2]
            for source in r["extra"].get("supersedes", ())
            if source in batch["snapshot"] and batch["snapshot"][source][0] != CONFLICT
        ]
        for k, r in pending.items()
    }
    splits = plan_splits(prior, pending, changes)
    # Insert active parents first, including those targeted by an existing conflict.
    for key, r in sorted(pending.items(), key=lambda kv: changes[kv[0]]["status"]):
        affected.update(r["topic_ids"])
        c = changes[key]
        metadata = _metadata(c, links.get(key))
        versions = versions_by_key[key]
        metadata["item_version"] = (
            max(versions) + 1 if versions and c.get("write_type") == "modify" else 1
        )
        if c["status"] == ARCHIVED and c["target_id"] in pending:
            metadata.update(
                successor_id=c["target_id"],
                successor_kind=changes[c["target_id"]].get("write_type", "overwrite"),
            )
        if historical := history.get(key):
            c = {**c, "status": ARCHIVED, "target_id": historical["parent_decision_id"]}
            metadata.update(
                historical_target=historical["id"],
                successor_id=historical.get("successor_id") or historical["parent_decision_id"],
                successor_kind=historical.get("successor_kind") or "overwrite",
                status_updated_by=c["target_id"],
            )
        cur.execute(
            sql.INSERT_DECISION,
            (
                key,
                space,
                r["topic_ids"],
                c["status"],
                owner_of(c, changes),
                r["content"],
                r["chat_time"],
                r["user_ids"],
                json_value({**r["extra"], **metadata}),
                r.get("embedding"),
            ),
        )
    for key, c in changes.items():
        if key not in batch["snapshot"]:
            continue
        if key in splits:
            split_topics(cur, space, key, splits[key])
            continue
        if history.get(c.get("target_id"), {}).get("id") == key:
            from .decision_targets import advance_history

            advance_history(
                cur,
                space,
                key,
                c["target_id"],
                batch["snapshot"][key][2],
                changes[c["target_id"]].get("write_type", "modify"),
            )
            continue
        # Physical ownership follows a replacement only for archived rows.
        # Unresolved objections remain attached to the version they dispute.
        owner = owner_of(c, changes)
        cur.execute(
            sql.REPARENT_DECISION_HISTORY,
            (owner, space, key),
        )
        metadata = _metadata(c, links.get(key))
        if known[key]["status"] == CONFLICT:
            metadata["objection_to"] = known[key]["parent_decision_id"]
            if c.get("leaving"):
                continue_objection(cur, space, known[key], c["leaving"])
            if changes.get(owner, {}).get("status") == CONFLICT:
                continue_objection(cur, space, known[key], pending[owner]["user_ids"])
                owner = owner_of(
                    {"status": ARCHIVED, "target_id": metadata["objection_to"]}, changes
                )
        if key in active and c["status"] == ARCHIVED:
            metadata.update(
                successor_id=c["target_id"],
                successor_kind=changes.get(c["target_id"], {}).get("write_type", "overwrite"),
            )
            if metadata["successor_kind"] == "modify":
                metadata["item_version"] = batch["snapshot"][key][2] + 1
        cur.execute(
            sql.UPDATE_DECISION_STATUS,
            (c["status"], owner, json_value(metadata), space, key),
        )
        if cur.rowcount != 1:
            raise StaleSnapshot("dec.status lost the expected prior decision")
    link_history(cur, space, pending, changes, history)
    # update_decision clears disputes using the parent's update_time as its fence.
    # Invalidate older edits once per surviving parent, even for child-only changes.
    parents = {change["target_id"] for change in changes.values() if change["status"] == CONFLICT}
    changed = changes.keys() | set((joins or {}).values())
    parents.update(
        row["parent_decision_id"]
        for row in prior
        if row["status"] == CONFLICT and row["id"] in changed
    )
    surviving = (parents & active) - changes.keys()
    if surviving:
        cur.execute(sql.TOUCH_DISPUTED_DECISIONS, (space, sorted(surviving)))
    return affected
