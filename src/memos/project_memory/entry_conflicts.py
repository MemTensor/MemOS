"""Per-operation conflict accounting stored with the S4 or Formation plan.

Only a *published* operation can consume an attempt. A claim, a model retry and
a queue wake-up are not writes. The stable slot is assigned before following an
overwrite, so a target change can't reset the clock or grow the denominator.
"""

from __future__ import annotations

from collections import defaultdict
from time import perf_counter
from typing import TYPE_CHECKING, Any

from memos.log import get_logger

from .add_store import read_space
from .config import s4_settings
from .entry_hot import _queued
from .entry_progress import applies_to
from .types import time_key


if TYPE_CHECKING:
    from .config import S4Settings


logger = get_logger(__name__)


def start_s4(plan: dict, now: float, events: list | None = None) -> float:
    """Keep the S3 handoff across claims. Recover pre-upgrade jobs from their events."""
    if "s4_started_at" not in plan:
        for item in events or ():
            event = item if isinstance(item, dict) else item.model_dump()
            if (
                event.get("stage") == "organize_topics"
                and event.get("event") == "stage_done"
                and (event.get("detail") or {}).get("next_stage") == "organize_entries"
            ) or (event.get("stage") == "organize_entries" and event.get("event") == "claimed"):
                entered = time_key(event.get("at"))
                if entered != float("-inf"):
                    now = entered
                    break
        plan["s4_started_at"] = now
    return plan["s4_started_at"]


def conflict_expired(started: float, now: float, retries: int, settings: S4Settings) -> bool:
    return (
        now - started >= settings.conflict_timeout_seconds
        and retries >= settings.min_conflict_retries
    )


def lock_space(
    cursor: Any, space: str, owner: str | None, phase: str, *, shared: bool = False
) -> dict | None:
    """Measure the locking SELECT, independently of merge queue or model wait."""
    start = perf_counter()
    try:
        return read_space(cursor, space, lock=True, shared=shared)
    finally:
        logger.info(
            "s4_space_lock space_id=%s episode_id=%s phase=%s elapsed_ms=%s",
            space,
            owner,
            phase,
            round((perf_counter() - start) * 1000),
        )


def timed_out(plan: dict) -> list[dict]:
    return [
        {"draft_id": did, "operation_id": slot, "episode_id": draft.get("episode_id"), **op}
        for did, draft in plan.get("s4_conflicts", {}).items()
        for slot, op in draft["ops"].items()
        if op["state"] == "timed_out"
    ]


def _failure_index(failures: list[dict]) -> dict:
    by_entry = defaultdict(list)
    for failure in failures:
        for key in failure["entry_ids"]:
            by_entry[key].append(failure)
    return by_entry


def _failure(index: dict, key: str, did: str) -> dict | None:
    for f in index.get(key, ()):
        if applies_to(f, did):
            return f
    return None


def _modify_conflict(failure: dict, kind: str = "decision") -> bool:
    # Old receipts sometimes have no type. Retain the modify default, but
    # never turn a known create, overwrite or join into a timed modification.
    return _queued({"entry_type": kind, **failure})


def snapshot_progress(plan: dict, changes: dict, now: float) -> dict:
    """Only count stale publications. Waiting and model validation have no snapshot cost."""
    waiting = set(changes.get("waiting_overviews", ()))
    conflicts = changes.get("stale_overviews")
    if conflicts is None:
        if changes.get("metadata_failed") or any(
            t.get("metadata_failed") for t in changes["topics"]
        ):
            return {}
        conflicts = set(changes.get("pending_overviews", ())) - waiting
    if not conflicts:
        return {}
    attempts = plan.setdefault("snapshot_attempts", {})
    started = start_s4(plan, now)
    for key in conflicts:
        attempts[key] = attempts.get(key, 0) + 1
    retries = min(attempts[key] for key in conflicts) - 1
    return {
        "snapshot_attempts": {key: attempts[key] for key in conflicts},
        "s4_elapsed_ms": max(0, round((now - started) * 1000)),
        "snapshot_exhausted": not waiting
        and conflict_expired(started, now, retries, s4_settings()),
    }


def rollback_progress(job: Any) -> tuple[int, float, bool]:
    """A rolled-back write has no partial receipt. Its fenced events survive worker replacement."""
    plan = getattr(job.organize_result, "topic_plan", None) or {}
    now = job.update_time.timestamp()
    started = start_s4(plan, now, job.stage_events)
    retries = 0
    for event in job.stage_events:
        detail = getattr(event, "detail", None) or {}
        if (
            getattr(event, "stage", None) == "organize_entries"
            and event.event == "stage_done"
            and detail.get("reason") == "SNAPSHOT_CHANGED"
            and detail.get("failure_phase") != "partial"
        ):
            retries += 1
    return retries, started, conflict_expired(started, now, retries, s4_settings())


def retry_reason(receipt: dict, failures: list[dict]) -> str:
    """One scheduling reason for both workers and detached Formation.

    Mixed batches still account for actual modifications separately in observe().
    """
    if receipt.get("metadata_failed") or any(
        f.get("reason") == "model_call_failed" for f in failures
    ):
        return "MODEL_CALL_FAILED"
    if receipt.get("snapshot_attempts") or set(receipt.get("pending_overviews", ())) - set(
        receipt.get("waiting_overviews", ())
    ):
        return "SNAPSHOT_CHANGED"
    if not failures and receipt.get("waiting_overviews"):
        return "OVERVIEW_QUEUE_WAIT"
    if failures and all(f.get("deferred") for f in failures):
        return "HOT_QUEUE_WAIT"
    if failures and all(f.get("deferred") or _modify_conflict(f) for f in failures):
        return "VERSION_CONFLICT"
    return "PREPARE_FAILED"


def wait_events(changes: dict, failures: list[dict]) -> list[dict]:
    """A blocked operation consumes neither a retry nor a model call."""
    events = []
    index = _failure_index([f for f in failures if f.get("deferred")])
    if not index:
        return events
    for did, item in changes.get("draft_entries", {}).items():
        for key in dict.fromkeys(item.get("entries", ())):
            if failure := _failure(index, key, did):
                events.append(
                    {
                        "reason": "HOT_QUEUE_WAIT",
                        "episode_id": item.get("episode_id") or changes.get("episode_id"),
                        "space_id": changes.get("space_id"),
                        "draft_id": did,
                        "operation_id": item.get("modifications", {}).get(key, key),
                        "entry_id": key,
                        "kind": item.get("kind"),
                        "roots": failure.get("roots", []),
                        "original_target": failure.get("source_id", key),
                        "expected_version": failure.get("expected_version"),
                        "actual_version": failure.get("actual_version"),
                        "target_mode": failure.get("target_mode"),
                        "write_type": failure.get("write_type") or "modify",
                        "warn": False,
                    }
                )
    return events


def observe(
    plan: dict,
    changes: dict,
    failures: list[dict],
    now: float,
    *,
    settings: S4Settings | None = None,
) -> list[dict]:
    """Account for this publication inside the fenced progress transaction.

    The caller persists the plan atomically with the entry updates, then emits
    the returned events only after the transaction commits. A detached batch
    can carry several Episodes. Their operations share one S4 quota.
    """
    settings = settings or s4_settings()
    index = _failure_index(failures)
    ledger = plan.setdefault("s4_conflicts", {})
    attempted = []
    episodes = [ep for assignment in plan.get("assignments", ()) for ep in assignment["episodes"]]
    if staged := plan.get("staging_episode"):
        episodes.append(staged)
    owners = {}
    tasks = {}
    for ep in episodes:
        for draft in ep.get("drafts", ()):
            owners[draft["draft_id"]] = ep.get("id")
            tasks[draft["draft_id"]] = draft.get("origin_task_id")
    for did, item in changes.get("draft_entries", {}).items():
        if item.get("dropped") or item.get("unresolved") or "rejection_reason" in item:
            continue
        source = item.get("episode_id") or owners.get(did) or changes.get("episode_id")
        slots = {}
        successful = set()
        for key in dict.fromkeys(item.get("entries", ())):
            failure = _failure(index, key, did)
            slot = item.get("modifications", {}).get(key)
            if not slot and not failure:
                # Successful creates, confirmations, overwrites and timeline
                # writes contribute to the receipt, never the conflict quota.
                successful.add(key)
                continue
            if item.get("kind") not in {"decision", "experience"}:
                continue
            if not slot:
                # A pre-upgrade plan can lack operation IDs. Never infer an
                # earlier clock or attempts from its old mixed failure counter.
                if (
                    "modifications" in item
                    or not failure
                    or not _modify_conflict(failure, item["kind"])
                ):
                    continue
                slot = key
            # A retargeted edit can carry both old and new receipt keys.
            # Count once and let an unresolved key override a successful alias.
            if slot not in slots or failure:
                slots[slot] = (key, failure)
        if successful:
            receipt = plan.setdefault("s4_committed", {}).setdefault(
                did, {"episode_id": source, "entries": []}
            )
            receipt["entries"] = sorted(successful.union(receipt["entries"]))
        for slot, (key, failure) in slots.items():
            draft = ledger.setdefault(did, {"episode_id": source, "ops": {}})
            op = draft["ops"].setdefault(slot, {"retries": 0, "state": "pending"})
            if op["state"] in {"committed", "timed_out"}:
                continue
            op["entry_id"] = key
            if failure and _modify_conflict(failure, item["kind"]):
                op.setdefault("original_target", failure.get("source_id", key))
                op["roots"] = failure.get("roots", [key])
                op["target_mode"] = failure.get("target_mode")
            elif not failure and op.get("roots"):
                row = changes.get("decision_batch", {}).get("rows", {}).get(key, {})
                op["roots"] = row.get("extra", {}).get("supersedes") or op["roots"]
            if failure and (failure.get("deferred") or not _modify_conflict(failure, item["kind"])):
                continue
            attempted.append((did, slot, item["kind"], failure))
    # A grant belongs to a distinct initial modification, even if its first
    # attempt succeeded. Never count repeated routing or a replay a second time.
    size = sum(len(draft["ops"]) for draft in ledger.values())
    draft_spent = {
        did: sum(o["retries"] for o in draft["ops"].values()) for did, draft in ledger.items()
    }
    spent = sum(draft_spent.values())
    quota = int(size * settings.warn_retry_ratio)
    events = wait_events(changes, failures)
    for did, slot, kind, failure in attempted:
        draft = ledger[did]
        owner = draft["episode_id"]
        op = draft["ops"][slot]
        op["state"] = "conflict" if failure else "committed"
        retry = "first_conflict_at" in op
        if not failure and not retry:
            continue
        first = op.setdefault("first_conflict_at", now)
        if retry:
            op["retries"] += 1
            spent += 1
            draft_spent[did] += 1
        started = plan.get("s4_started_at", first)
        if failure and conflict_expired(started, now, op["retries"], settings):
            op["state"] = "timed_out"
        over = draft_spent[did] > settings.warn_retries or spent > quota
        warn = retry and over and not draft.get("warned")
        if warn:
            draft["warned"] = True
        details = failure or {}
        events.append(
            {
                "reason": "VERSION_CONFLICT" if failure else "RETRY_SUCCEEDED",
                "episode_id": owner or changes.get("episode_id"),
                "space_id": changes.get("space_id"),
                "draft_id": did,
                "operation_id": slot,
                "kind": kind,
                "write_type": details.get("write_type") or "modify",
                "expected_version": details.get("expected_version"),
                "actual_version": details.get("actual_version"),
                **op,
                "elapsed_ms": max(0, round((now - first) * 1000)),
                "s4_started_at": started,
                "s4_elapsed_ms": max(0, round((now - started) * 1000)),
                "task_retries": spent,
                "draft_retries": draft_spent[did],
                "quota": quota,
                "warn": warn,
            }
        )
    for event in events:
        did = event["draft_id"]
        event["task_id"] = tasks.get(did)
        event["episode_id"] = event.get("episode_id") or owners.get(did)
        slot = event["operation_id"]
        if original := ledger.get(did, {}).get("ops", {}).get(slot, {}).get("original_target"):
            event["original_target"] = original
    return events


def emit(events: list[dict]) -> None:
    """Only log identifiers and control data, never model inputs or responses."""
    for event in events:
        method = logger.warning if event["warn"] else logger.info
        method("s4_operation %s", event)


def retryable(plan: dict, failures: list[dict]) -> list[dict]:
    """Remove only timed-out operations. Other drafts may share the same target."""
    expired = timed_out(plan)
    if not expired:
        return failures
    blocked = defaultdict(set)
    for op in expired:
        blocked[op["entry_id"]].add(op["draft_id"])
    result = []
    for failure in failures:
        owners = failure.get("deferred_drafts") or failure.get("draft_ids")
        if not any(key in blocked for key in failure["entry_ids"]):
            result.append(failure)
            continue
        for key in failure["entry_ids"]:
            if not blocked[key]:
                result.append({**failure, "entry_ids": [key]})
            elif owners and (remaining := set(owners) - blocked[key]):
                result.append({**failure, "entry_ids": [key], "draft_ids": sorted(remaining)})
    return result
