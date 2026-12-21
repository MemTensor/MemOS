"""Account for Add processing time using the boundaries known at each claim."""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta

from .add_layout import aware_time


Span = tuple[datetime, datetime, str]
# An instant belongs to one phase, even across simultaneous Episodes. A local
# delay must elapse before the predecessor can be the sole remaining blocker.
_PRIORITY = (
    "run_ms",
    "attachment_wait_ms",
    "retry_wait_ms",
    "deferred_ms",
    "predecessor_wait_ms",
    "queue_ms",
    "unknown_ms",
    "other_ms",
)


def phase_totals(spans: list[Span]) -> dict[str, int]:
    """Sweep the union once. Round cumulative time to avoid per-event rounding drift."""
    points = []
    for start, end, name in spans:
        if start < end:
            points.extend(((start, name, 1), (end, name, -1)))
    totals = dict.fromkeys(_PRIORITY, 0)
    active = Counter()
    previous = None
    elapsed = timedelta()
    for at, name, delta in sorted(points):
        if previous is not None and previous < at and active:
            phase = next(key for key in _PRIORITY if active[key])
            before = round(elapsed.total_seconds() * 1000)
            elapsed += at - previous
            totals[phase] += round(elapsed.total_seconds() * 1000) - before
        active[name] += delta
        if not active[name]:
            del active[name]
        previous = at
    return totals


class EpisodeClock:
    """Pair a worker's release with its next claim, including legacy publications."""

    def __init__(self, closed: datetime | None):
        self.spans: list[Span] = []
        self.since = closed
        self.release: dict = {}
        self.published: datetime | None = None
        self.running: dict[str, datetime] = {}

    def enqueue(self, at: datetime, detail: dict) -> None:
        self.since, self.release, self.published = at, detail, None

    def _delay(self, start: datetime, end: datetime) -> datetime | None:
        kind = self.release.get("next_stage")
        if kind not in ("retry_wait", "deferred"):
            return start
        if "retry_at" not in self.release:
            # The old publisher marked the end of backoff. Without either
            # boundary there is no way to separate a late pickup from a delay.
            deadline = self.published
        else:
            deadline = aware_time(self.release["retry_at"], start)
        if deadline is None:
            return None
        phase = "retry_wait_ms"
        if kind == "deferred":
            phase = (
                "attachment_wait_ms"
                if self.release.get("reason") == "ATTACHMENTS_PENDING"
                else "deferred_ms"
            )
        stop = min(end, max(start, deadline))
        self.spans.append((start, stop, phase))
        return stop

    def claim(self, at: datetime, detail: dict) -> datetime | None:
        timing = detail.get("timing")
        start = self.since
        if token := detail.get("token"):
            self.running[token] = at
        if self.published is not None:
            if start is not None:
                self._delay(start, at)
            ready = min(self.published, at)
        elif timing is None:
            if start is not None:
                self.spans.append((start, at, "unknown_ms"))
            ready = None
        else:
            expired = aware_time(timing.get("lease_expired_at"))
            if expired is not None:
                # The old worker never reported an end. Its work is unknown.
                for lost in list(self.running):
                    if lost != token:
                        self.spans.append((self.running.pop(lost), expired, "unknown_ms"))
                start = expired
            elif not self.release:
                # Split-off Episodes start at S2, possibly well after the original close.
                enqueued = aware_time(timing.get("enqueued_at"))
                if enqueued is not None:
                    start = max(start, enqueued) if start else enqueued
            ready = self._delay(start, at) if start is not None else None
            released = aware_time(timing.get("predecessor_at"))
            if ready is not None and released is not None:
                stop = min(at, max(ready, released))
                self.spans.append((ready, stop, "predecessor_wait_ms"))
                ready = stop
            elif ready is None or timing.get("has_predecessor"):
                if ready or start:
                    self.spans.append((ready or start, at, "unknown_ms"))
                ready = None
        if ready is not None:
            self.spans.append((ready, at, "queue_ms"))
        self.since = self.published = None
        self.release = {}
        return ready

    def done(self, at: datetime, detail: dict) -> None:
        start = self.running.pop(detail.get("token"), None)
        if start is not None:
            if "run_ms" in detail:
                end = start + timedelta(milliseconds=detail["run_ms"] or 0)
                self.spans.append((start, min(end, at), "run_ms"))
            else:
                self.spans.append((start, at, "unknown_ms"))
        if detail.get("applied"):
            self.enqueue(at, detail)

    def intervals(
        self, closed: datetime | None, end: datetime | None, *, pending: bool
    ) -> list[Span]:
        if end is None:
            return self.spans
        if pending and self.since is not None:
            self._delay(self.since, end)
        for start in self.running.values():
            self.spans.append((start, end, "unknown_ms"))
        if closed is None:
            return self.spans
        # Save/commit overhead is the uncovered part of the processing interval.
        self.spans.append((closed, end, "other_ms" if self.spans else "unknown_ms"))
        return [(max(a, closed), min(b, end), key) for a, b, key in self.spans]
