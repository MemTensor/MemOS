"""Durable Add time budgets. Epoch seconds here always come from PostgreSQL."""

from datetime import datetime

from memos.project_dbs.item import AddStage


BUDGET_SECONDS = 2 * 60 * 60


def suspend(clock: dict, now: float) -> dict:
    """Leave only consumed time while an Episode is staged or changing groups."""
    if not (group := clock.get("running")):
        return clock
    stopped = {key: value for key, value in clock.items() if key not in ("running", "until")}
    stopped[group] = max(stopped.get(group, 0), BUDGET_SECONDS - remaining(clock, now))
    return stopped


def resume(clock: dict, group: str, ready: float) -> dict:
    """A retry, lease change or partial commit must never move the deadline."""
    if clock.get("running") == group:
        return clock
    return {**clock, "running": group, "until": ready + BUDGET_SECONDS - clock.get(group, 0)}


def remaining(clock: dict, now: float) -> float:
    return max(0.0, clock["until"] - now)


def claim_clock(clock: dict, stage: AddStage, timing: dict, now: datetime) -> dict:
    """The previous stage enqueued this job. A predecessor can delay eligibility."""
    group = "entries" if stage == AddStage.ORGANIZE_ENTRIES else "prepare"
    if clock.get("running") == group:
        return clock
    enqueued = timing.get("enqueued_at")
    released = timing.get("predecessor_at")
    ready = datetime.fromisoformat(enqueued) if enqueued else now
    stopped = suspend(clock, ready.timestamp())
    if released:
        ready = max(ready, datetime.fromisoformat(released))
    elif timing.get("has_predecessor"):
        # Old jobs may have no predecessor release event. Don't bill unknown waits.
        ready = now
    return resume(stopped, group, min(ready, now).timestamp())
