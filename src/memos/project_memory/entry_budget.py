"""Bound one extraction or entry preparation, including synchronous providers that cannot be cancelled."""

from __future__ import annotations

import threading
import time

from concurrent.futures import Future
from contextvars import ContextVar, copy_context
from datetime import timedelta
from typing import TYPE_CHECKING, TypeVar

from memos.project_dbs.exceptions import LeaseLostError

from .config import s4_settings


if TYPE_CHECKING:
    from collections.abc import Callable


MAX_SECONDS = s4_settings().prepare_seconds
T = TypeVar("T")
_active: ContextVar[tuple[float, threading.Event] | None] = ContextVar("entry_run", default=None)


def retry_delay(attempt: int) -> timedelta:
    """Cap both exponent and delay, even for old jobs with very high retry counts."""
    return timedelta(
        seconds=min(60, s4_settings().model_retry_seconds * 2 ** min(6, max(0, attempt)))
    )


def remaining() -> float | None:
    """Check before each provider call, including retries and checkpoints."""
    active = _active.get()
    if not active:
        return None
    until, cancelled = active
    if cancelled.is_set():
        raise LeaseLostError("Project Add stage cancelled")
    left = until - time.monotonic()
    if left <= 0:
        raise TimeoutError("Project Add stage deadline")
    return left


def guarded(
    work: Callable[[], T],
    renew: Callable[[], None],
    interval: float,
    *,
    seconds: float | None = None,
) -> T:
    """Only the caller may commit. A late provider response has no write authority."""
    if seconds is not None and seconds <= 0:
        raise TimeoutError("Project Add stage deadline")
    deadline = time.monotonic() + (MAX_SECONDS if seconds is None else min(MAX_SECONDS, seconds))
    cancelled = threading.Event()
    result: Future[T] = Future()

    def run() -> None:
        _active.set((deadline, cancelled))
        try:
            result.set_result(work())
        except BaseException as exc:
            result.set_exception(exc)

    context = copy_context()
    threading.Thread(
        target=context.run, args=(run,), daemon=True, name="project-add-prepare"
    ).start()
    try:
        while True:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("Project Add stage deadline")
            try:
                outcome = result.result(timeout=min(left, interval))
            except TimeoutError:
                if result.done():
                    return result.result()
                if time.monotonic() < deadline:
                    renew()
            else:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Project Add stage deadline")
                return outcome
    finally:
        cancelled.set()
