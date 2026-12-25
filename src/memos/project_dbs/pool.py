"""Shared PostgreSQL connections. Never hold the queue lock during network I/O."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from contextvars import ContextVar, copy_context
from threading import Condition
from time import monotonic, sleep
from typing import Any

from memos.project_dbs.exceptions import PoolCapacityError, ProjectDBError
from memos.utils import timed_stage


_scene: ContextVar[str] = ContextVar("project_db_scene", default="other")


@contextmanager
def db_context(scene: str) -> Iterator[None]:
    token = _scene.set(scene)
    try:
        yield
    finally:
        _scene.reset(token)


_deadline: ContextVar[float | None] = ContextVar("project_db_deadline", default=None)


@contextmanager
def db_deadline(deadline: float) -> Iterator[None]:
    """Limit nested checkouts and statements, including copied search worker contexts."""
    current = _deadline.get()
    token = _deadline.set(min(current, deadline) if current is not None else deadline)
    try:
        yield
    finally:
        _deadline.reset(token)


def remaining_seconds(limit: float | None = None) -> float | None:
    deadline = _deadline.get()
    if deadline is None:
        return limit
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError("Project DB deadline expired")
    return remaining if limit is None else min(limit, remaining)


def statement_ms(limit: float | None) -> int | None:
    # PostgreSQL interprets zero as "disable statement_timeout".
    remaining = remaining_seconds()
    if remaining is None:
        return None if limit is None else round(limit)
    return max(1, int(1000 * remaining if limit is None else min(limit, 1000 * remaining)))


_capacity: ContextVar[float | None] = ContextVar("project_db_capacity_wait", default=None)


@contextmanager
def wait_for_capacity(seconds: float) -> Iterator[None]:
    """Allow a longer wait per checkout, without extending a caller's DB deadline."""
    outer = _capacity.get()
    token = _capacity.set(seconds if outer is None else min(seconds, outer))
    try:
        yield
    finally:
        _capacity.reset(token)


def is_pool_busy(error: BaseException) -> bool:
    """Distinguish pool exhaustion from driver failures and statement deadlines."""
    if isinstance(error, PoolCapacityError):
        return True
    try:
        from psycopg2.pool import PoolError
    except ImportError:
        return False
    return isinstance(error, PoolError) and str(error) == "connection pool exhausted"


def checkout(pool: Any) -> Any:
    """Only retry acquisition. A transaction must never be replayed here."""
    budget = _capacity.get()
    if budget is None or isinstance(pool, ProjectConnectionPool):
        return pool.getconn()
    # Legacy psycopg2 pools reject a full checkout immediately. A closed pool
    # and a failed physical connection must still propagate to the caller.
    deadline = monotonic() + budget
    delay = 0.01
    remaining_seconds()
    while True:
        try:
            return pool.getconn()
        except Exception as exc:
            if isinstance(exc, PoolCapacityError) or not is_pool_busy(exc):
                raise
            pause = remaining_seconds(min(delay, deadline - monotonic()))
            if pause is not None and pause > 0:
                sleep(pause)
            remaining_seconds()
            if monotonic() >= deadline:
                raise PoolCapacityError("Project DB pool remained full") from exc
        delay = min(delay * 2, 0.25)


class ProjectConnectionPool:
    """Bounded idle queue with on-demand background creation and synchronous prewarming."""

    def __init__(
        self, minconn: int, maxconn: int, *, wait_timeout: float = 30, **options: Any
    ) -> None:
        import psycopg2

        self._wait_timeout = wait_timeout
        self._options = options
        self.minconn = minconn
        self.maxconn = maxconn
        self._condition = Condition()
        self._idle: list[Any] = []
        self._connections: set[Any] = set()
        self._opening = self._waiting = self._failed_opens = 0
        self._closed = False
        self._workers = ThreadPoolExecutor(min(maxconn, 4), thread_name_prefix="project-connect")
        try:
            for _ in range(minconn):
                conn = psycopg2.connect(**options)
                self._connections.add(conn)
                self._idle.append(conn)
        except BaseException:
            self.closeall()
            raise

    def _open(self) -> None:
        import psycopg2

        with self._condition:
            if self._closed or self._waiting <= len(self._idle):
                self._opening -= 1
                return
        started = monotonic()
        conn = None
        failure = "error"
        try:
            conn = psycopg2.connect(**self._options)
        except Exception as exc:
            failure = type(exc).__name__
        finally:
            elapsed_ms = (monotonic() - started) * 1000
            with self._condition:
                self._opening -= 1
                # Each unsuccessful physical connection fails at most one checkout.
                if conn is None and self._waiting:
                    self._failed_opens += 1
                discard = self._closed or len(self._idle) >= max(self.minconn, self._waiting, 1)
                if conn is not None and not discard:
                    self._connections.add(conn)
                    self._idle.append(conn)
                self._condition.notify_all()
            if conn is not None and discard:
                conn.close()
            with suppress(Exception):
                timed_stage.emit_now(
                    "project_db",
                    "pool",
                    event="pool_connect",
                    scene=_scene.get(),
                    result="success" if conn is not None else failure,
                    connect_ms=round(elapsed_ms, 3),
                )

    def _report(self, started: float, metric: str) -> None:
        elapsed = (monotonic() - started) * 1000
        if elapsed >= 10:
            with suppress(Exception):
                timed_stage.emit_now(
                    "project_db", "pool", scene=_scene.get(), **{metric: round(elapsed, 3)}
                )

    def getconn(self) -> Any:
        started = monotonic()
        try:
            return self._checkout(started)
        finally:
            self._report(started, "pool_acquire_ms")

    def _checkout(self, started: float) -> Any:
        capacity = _capacity.get()
        connect_until = started + self._wait_timeout
        with self._condition:
            self._waiting += 1
            try:
                while True:
                    if self._closed:
                        raise ProjectDBError("Project DB pool closed")
                    # The outer deadline always wins. Only time spent waiting
                    # for borrowed slots uses the extended capacity budget.
                    timeout = remaining_seconds()
                    full = len(self._connections) == self.maxconn and not self._idle
                    if capacity is not None and full:
                        left = started + capacity - monotonic()
                        if left <= 0:
                            raise PoolCapacityError("Project DB pool remained full")
                        self._condition.wait(min(left, timeout) if timeout is not None else left)
                        # A dirty return may require opening a replacement.
                        connect_until = monotonic() + self._wait_timeout
                        continue
                    if self._wait_timeout:
                        left = connect_until - monotonic()
                        if left <= 0:
                            raise TimeoutError("Project DB deadline expired")
                        timeout = min(left, timeout) if timeout is not None else left
                    if self._idle:
                        return self._idle.pop()
                    if self._failed_opens:
                        self._failed_opens -= 1
                        raise ProjectDBError("Project DB connection failed")
                    if (
                        self._opening < self._waiting
                        and len(self._connections) + self._opening < self.maxconn
                    ):
                        self._workers.submit(copy_context().run, self._open)
                        self._opening += 1
                    self._condition.wait(timeout)
            finally:
                self._waiting -= 1
                if not self._waiting:
                    self._failed_opens = 0

    def putconn(self, conn: Any) -> None:
        from psycopg2.extensions import TRANSACTION_STATUS_IDLE

        started = monotonic()
        # A failed transaction must never reach the next tenant. Discarding also rolls it back.
        reusable = not conn.closed and conn.info.transaction_status == TRANSACTION_STATUS_IDLE
        with self._condition:
            if self._closed:
                return
            if conn not in self._connections or conn in self._idle:
                raise ProjectDBError("Connection was not checked out from this pool")
            discard = not reusable or len(self._idle) >= max(self.minconn, self._waiting)
            if discard:
                self._connections.discard(conn)
            else:
                self._idle.append(conn)
            self._condition.notify_all()
        if discard and not conn.closed:
            conn.close()

        self._report(started, "pool_return_ms")

    def closeall(self) -> None:
        with self._condition:
            self._closed = True
            connections, self._connections = self._connections, set()
            self._idle.clear()
            self._condition.notify_all()
        self._workers.shutdown(wait=False, cancel_futures=True)
        for conn in connections:
            with suppress(Exception):
                conn.close()
