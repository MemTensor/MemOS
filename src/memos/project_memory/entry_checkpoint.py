"""Cache validated results by input digest. Keep retry feedback separate from results."""

from __future__ import annotations

import hashlib
import json
import threading

from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy
from typing import TYPE_CHECKING, Any

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_store import json_value
from .entry_budget import remaining
from .judge import ModelError


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

_versions: ContextVar[dict | None] = ContextVar("decision_versions", default=None)


@contextmanager
def decision_versions(labels: dict, snapshot: dict) -> Iterator[None]:
    token = _versions.set({label: (key, snapshot.get(key)) for key, label in labels.items()})
    try:
        yield
    finally:
        _versions.reset(token)


_current: ContextVar[tuple | None] = ContextVar("entry_checkpoint", default=None)


def active() -> bool:
    return _current.get() is not None


def digest(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(
            value, sort_keys=True, default=str, separators=(",", ":"), ensure_ascii=False
        ).encode()
    ).hexdigest()


@contextmanager
def checkpoints(saved: dict, persist: Callable) -> Iterator[None]:
    token = _current.set((dict(saved), persist, threading.Lock()))
    try:
        yield
    finally:
        _current.reset(token)


def memo(scope: str, inputs: Any, compute: Callable, *, retry: dict | None = None) -> Any:
    """Sequential windows can opt into one pending correction for the failed window."""
    context = _current.get()
    if not context:
        return compute()
    records, persist, lock = context
    versions = _versions.get() or {}
    if scope == "dec.status" and versions:
        versions = {r["id"]: versions.get(r["id"]) for r in inputs[0] + inputs[1]}
    key = digest([1, scope, inputs, versions])
    retry_key = f"{scope}.retry"
    remaining()
    with lock:
        if key in records:
            return deepcopy(records[key])
        prior = records.get(retry_key) if retry is not None else None
        if retry is not None and prior and prior["key"] == key:
            retry.update(deepcopy(prior["state"]))

    def save(delta: dict) -> None:
        with lock:
            remaining()
            persist(delta)
            records.update(deepcopy(delta))

    try:
        result = compute()
    except ModelError:
        if retry or prior:
            save({retry_key: {"key": key, "state": retry} if retry else None})
        raise
    # Clear a pending correction in the same write as the validated result.
    delta = {key: result}
    if prior:
        delta[retry_key] = None
    save(delta)
    return result


@contextmanager
def online(store: Any, job: Any, plan: dict) -> Iterator[None]:
    if not getattr(job, "lease_token", None):
        yield
        return
    state = job.organize_result.model_dump(mode="json") if job.organize_result else {}
    saved = state.get("s4_checkpoint") or {}
    identity = digest(
        [
            job.episode_id,
            plan.get("attachment"),
            plan.get("timeline_routes"),
            plan.get("entry_routes"),
        ]
    )
    records = saved.get("records", {}) if saved.get("plan") == identity else {}

    def persist(delta):
        records.update(delta)
        with store.transaction() as cur:
            cur.execute(sql.lock_add_job(), (job.episode_id,))
            cur.execute(
                sql.SAVE_ENTRY_CHECKPOINT,
                (
                    json_value({"s4_checkpoint": {"plan": identity, "records": records}}),
                    job.episode_id,
                    job.lease_token,
                ),
            )
            if not cur.rowcount:
                raise LeaseLostError("Entry checkpoint lost ownership")

    with checkpoints(records, persist):
        yield
    if plan.get("attachment"):
        # advance_job replaces organize_result. Carry forward fenced publications,
        # never the working copy with temporary deferrals and skipped drafts.
        episode = store.load_episode(job.episode_id)
        if not episode or not episode["topic_plan"]:
            raise LeaseLostError("Entry plan no longer exists")
        state["topic_plan"] = episode["topic_plan"]
    if records or plan.get("attachment"):
        from memos.project_dbs.item import JsonPart

        job.organize_result = JsonPart.model_validate(
            {**state, "s4_checkpoint": {"plan": identity, "records": records}}
        )


def windows(rows: list[dict]) -> Iterator[list[dict]]:
    batch = []
    used = 0
    for row in rows:
        size = len(json.dumps(row, ensure_ascii=False, default=str))
        if batch and (used + size > 12000 or len(batch) >= 12):
            yield batch
            used = 0
            batch = []
        used += size
        batch.append(row)
    if batch:
        yield batch
