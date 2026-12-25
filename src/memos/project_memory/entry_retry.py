"""S4 retries for failed preparation or publication, separate from edit conflicts."""

from __future__ import annotations

import random

from datetime import timedelta

from memos.project_dbs.exceptions import ProjectDBError

from .config import s4_settings
from .judge import ModelError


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
