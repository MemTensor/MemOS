"""Charge actual S4 work, including guaranteed retries, once per draft per run."""

from collections import deque
from collections.abc import Callable
from threading import Lock
from time import monotonic

from memos.log import get_logger

from .config import S4Settings, s4_settings


logger = get_logger(__name__)


class RetryQuota:
    def __init__(self, settings: S4Settings, clock: Callable[[], float] = monotonic) -> None:
        self.settings = settings
        self.clock = clock
        self._events: deque[tuple[float, int, int]] = deque()
        self._first = self._retries = 0
        self._lock = Lock()

    def record(self, rounds: list[int], episode_id: str) -> None:
        """Measure all work. A busy window can warn but cannot reject a draft."""
        if not rounds:
            return
        policy = self.settings
        first = rounds.count(0)
        cost = len(rounds) - first
        with self._lock:
            now = self.clock()
            while self._events and self._events[0][0] <= now - policy.window_seconds:
                _, initial, spent = self._events.popleft()
                self._first -= initial
                self._retries -= spent
            self._first += first
            self._retries += cost
            self._events.append((now, first, cost))
            normal, retries = self._first, self._retries
        highest = max(rounds)
        if highest <= policy.guaranteed_retries:
            return
        if highest > policy.max_retries:
            event = "s4_retry_limit"
        elif retries > int(normal * policy.retry_ratio):
            event = "s4_retry_ratio"
        else:
            return
        logger.warning(
            "Project Add event=%s episode_id=%s round=%d window_retries=%d window_initial=%d",
            event,
            episode_id,
            highest,
            retries,
            normal,
        )


quota = RetryQuota(s4_settings())
