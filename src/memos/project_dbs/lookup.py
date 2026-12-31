"""One wall-clock budget for a project lookup, including the executor queue."""

from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.pool import db_deadline, execute_search, remaining_seconds, statement_ms


class LookupTiming:
    def __init__(self, timeout: float):
        self.timeout = timeout
        self.starts = {"queue": monotonic()}

    def summary(self) -> str:
        # A timeout can be logged by the event loop while the worker is still in SQL.
        starts = self.starts.copy()
        now = monotonic()
        stage = next(reversed(starts))
        durations = {}
        end = now
        for name, start in reversed(starts.items()):
            durations[name] = (end - start) * 1000
            end = start
        return (
            f"stage={stage} budget_ms={self.timeout * 1000:.1f} "
            f"total_ms={(now - starts['queue']) * 1000:.1f} "
            + " ".join(f"{key}_ms={durations[key]:.1f}" for key in starts)
        )


_lookup: ContextVar[LookupTiming | None] = ContextVar("project_lookup", default=None)


@contextmanager
def lookup_budget(timeout: float) -> Iterator[LookupTiming]:
    """asyncio.to_thread copies this context, including the absolute DB deadline."""
    timing = LookupTiming(timeout)
    token = _lookup.set(timing)
    try:
        with db_deadline(timing.starts["queue"] + timeout):
            yield timing
    finally:
        _lookup.reset(token)


def lookup_stage(name: str) -> None:
    if (timing := _lookup.get()) is not None:
        remaining_seconds()  # Don't start another phase after the caller's deadline.
        timing.starts[name] = monotonic()


def execute_lookup(cur: Any, query: str, params: Sequence[Any], operation: str = "lookup") -> None:
    """Recompute the remaining budget before each read, including child and evidence rows."""
    if _lookup.get() is not None:
        # SET LOCAL is transaction-scoped. Keep it with the query in one psycopg2 round trip.
        timeout = statement_ms(None)
        cur.execute(f"{sql.SET_TIMEOUT}; {query}", (f"{timeout}ms", *params))
    else:
        # These queries are also used by Search and Add under their own timeouts.
        execute_search(cur, operation, query, params)
