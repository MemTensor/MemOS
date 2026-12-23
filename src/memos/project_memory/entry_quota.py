"""Charge actual S4 work, including guaranteed retries, once per draft per run."""

from collections import deque
from collections.abc import Callable
from threading import Lock
from time import monotonic
from typing import Any

from .config import S4Settings, s4_settings


class RetryQuota:
    def __init__(self, settings: S4Settings, clock: Callable[[], float] = monotonic) -> None:
        self.settings = settings
        self.clock = clock
        self._events: deque[tuple[float, int, int]] = deque()
        self._first = self._retries = 0
        self._lock = Lock()

    def reserve(self, rounds: dict[str, int]) -> set[str]:
        """Prioritize initial writes and guaranteed retries before optional retries."""
        if self.admit(list(rounds.values())):
            return set()
        mandatory = [n for n in rounds.values() if n <= self.settings.guaranteed_retries]
        self.admit(mandatory)
        return {
            did
            for did, n in rounds.items()
            if n > self.settings.guaranteed_retries and not self.admit([n])
        }

    def admit(self, rounds: list[int]) -> bool:
        """Round zero is normal work. Reserve a dependent batch atomically."""
        if not rounds:
            return True
        policy = self.settings
        if max(rounds) > policy.max_retries:
            return False
        first = rounds.count(0)
        cost = len(rounds) - first
        with self._lock:
            now = self.clock()
            while self._events and self._events[0][0] <= now - policy.window_seconds:
                _, initial, spent = self._events.popleft()
                self._first -= initial
                self._retries -= spent
            if max(rounds) > policy.guaranteed_retries and self._retries + cost > int(
                (self._first + first) * policy.retry_ratio
            ):
                return False
            self._first += first
            self._retries += cost
            self._events.append((now, first, cost))
            return True


quota = RetryQuota(s4_settings())


def exhausted(job: Any, reason: str, retries: int) -> dict[str, Any]:
    """PipelineError for an exhausted S4 operation. Unregistered codes stay null."""
    if reason == "VERSION_CONFLICT":
        reason = "VERSION_CONFLICT_RETRY_EXHAUSTED"
    return {
        "code": None,
        "reason": reason,
        "message": "项目记忆条目写入重试已耗尽",
        "origin": {"module": "EntryStep", "operation": "write", "stage": "organizing"},
        "context": {
            "task_id": next(iter(getattr(job, "task_ids", []) or []), None),
            "episode_id": job.episode_id,
            "space_id": getattr(job, "space_id", None),
        },
        "retryable": False,
        "retry_exhausted": True,
        "attempt": retries + 1,
        "causes": [],
        "causes_truncated": False,
        "partial_result": {
            "trajectory_saved": True,
            "preparation": "invalidated",
            "commit_state": "not_committed",
            "commit_receipt": None,
            "topic_ids": list(job.topic_ids or []),
            "created_topic_ids": [],
            "staged_episode_ids": [],
        },
    }
