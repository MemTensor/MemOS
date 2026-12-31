"""S4 retries for failed preparation or publication, separate from edit conflicts."""

from __future__ import annotations

import random

from datetime import timedelta
from typing import TYPE_CHECKING

from memos.project_dbs.exceptions import ProjectDBError

from .config import s4_settings
from .judge import ModelError


if TYPE_CHECKING:
    from memos.project_dbs.item import AddJob


def request_outage(failures: list[dict]) -> bool:
    """Only a failed provider request qualifies. Validation still has a finite retry count."""
    models = [f for f in failures if f.get("reason") == "model_call_failed"]
    return bool(models) and all(f.get("category") == "request" for f in models)


def provider_deadline(job: AddJob) -> float:
    """Continue the last failed request across workers, using DB claim time.

    Only failure records start a window. A queued edit or a normal first
    dispatch cannot time out just because a job spent hours waiting.
    """
    for event in reversed(job.stage_events):
        if event.event == "stage_done":
            detail = getattr(event, "detail", None) or {}
            if detail.get("reason") == "POOL_BUSY":
                continue
            if until := detail.get("provider_deadline"):
                return until
            break
    return job.update_time.timestamp() + s4_settings().provider_timeout_seconds


def failure_reason(error: BaseException) -> str:
    """Include driver exceptions that pass through the storage transaction unchanged."""
    if isinstance(error, ConnectionError | ProjectDBError):
        return "STORE_UNAVAILABLE"
    if isinstance(error, ModelError | TimeoutError):
        return "MODEL_CALL_FAILED"
    try:
        from psycopg2 import InterfaceError, OperationalError
        from psycopg2.pool import PoolError
    except ImportError:
        return "PREPARE_FAILED"
    if isinstance(error, InterfaceError | OperationalError | PoolError):
        return "STORE_UNAVAILABLE"
    return "PREPARE_FAILED"


def retry_delay(attempt: int) -> timedelta:
    """Zero-based backoff. Persist the deadline so no thread sleeps with a lease."""
    settings = s4_settings()
    ceiling = min(settings.retry_max_seconds, settings.model_retry_seconds * 2 ** min(attempt, 30))
    return timedelta(seconds=random.uniform(0.8 * ceiling, ceiling))
