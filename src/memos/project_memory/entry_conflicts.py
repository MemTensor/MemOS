"""Per-operation conflict accounting stored with the S4 or Formation plan.

Only a *published* operation can consume an attempt. A claim, a model retry and
a queue wake-up are not writes. The stable slot is assigned before following an
overwrite, so a target change can't reset the clock or grow the denominator.
"""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING

from memos.log import get_logger

from .config import s4_settings


if TYPE_CHECKING:
    from .config import S4Settings


logger = get_logger(__name__)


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
        drafts = f.get("deferred_drafts") or f.get("draft_ids")
        if not drafts or did in drafts:
            return f
    return None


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
    can carry several Episodes. Keep each source Episode's S4 totals separate.
    """
    settings = settings or s4_settings()
    index = _failure_index(failures)
    ledger = plan.setdefault("s4_conflicts", {})
    attempted = []
    for did, item in changes.get("draft_entries", {}).items():
        if item.get("kind") not in {"decision", "experience"}:
            continue
        for key in dict.fromkeys(item.get("entries", ())):
            failure = _failure(index, key, did)
            slot = item.get("modifications", {}).get(key)
            if not slot:
                # A pre-upgrade plan can lack operation IDs. Never infer an
                # earlier clock or attempts from its old mixed failure counter.
                if (
                    "modifications" in item
                    or not failure
                    or failure.get("reason") != "version_conflict"
                ):
                    continue
                slot = key
            draft = ledger.setdefault(did, {"episode_id": item.get("episode_id"), "ops": {}})
            op = draft["ops"].setdefault(slot, {"retries": 0, "state": "pending"})
            if op["state"] in {"committed", "timed_out"}:
                continue
            op["entry_id"] = key
            if failure and (failure.get("deferred") or failure.get("reason") != "version_conflict"):
                continue
            attempted.append((did, slot, item["kind"], failure))
    # A grant belongs to a distinct initial modification, even if its first
    # attempt succeeded. Never count repeated routing or a replay a second time.
    sizes, spent, draft_spent = defaultdict(int), defaultdict(int), defaultdict(int)
    for did, draft in ledger.items():
        owner = draft["episode_id"]
        sizes[owner] += len(draft["ops"])
        draft_spent[did] = sum(o["retries"] for o in draft["ops"].values())
        spent[owner] += draft_spent[did]

    events = []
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
            spent[owner] += 1
            draft_spent[did] += 1
        if (
            failure
            and now - first >= settings.conflict_timeout_seconds
            and op["retries"] >= settings.min_conflict_retries
        ):
            op["state"] = "timed_out"
        quota = int(sizes[owner] * settings.warn_retry_ratio)
        over = draft_spent[did] > settings.warn_retries or spent[owner] > quota
        warn = retry and over and not draft.get("warned")
        if warn:
            draft["warned"] = True
        details = failure or {}
        events.append(
            {
                "episode_id": owner or changes.get("episode_id"),
                "space_id": changes.get("space_id"),
                "draft_id": did,
                "operation_id": slot,
                "kind": kind,
                "roots": details.get("roots", []),
                "expected_version": details.get("expected_version"),
                "actual_version": details.get("actual_version"),
                **op,
                "elapsed_ms": max(0, round((now - first) * 1000)),
                "task_retries": spent[owner],
                "draft_retries": draft_spent[did],
                "quota": quota,
                "warn": warn,
            }
        )
    return events


def emit(events: list[dict]) -> None:
    """Only log identifiers and control data, never model inputs or responses."""
    for event in events:
        method = logger.warning if event["warn"] else logger.info
        method("S4 conflict %s", event)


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
