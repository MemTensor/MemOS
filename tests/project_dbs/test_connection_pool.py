"""A slow physical connection must not stall other transactions on the shard."""

from concurrent.futures import ThreadPoolExecutor
from threading import Event
from time import monotonic
from unittest.mock import Mock

import pytest


def test_checkin_unblocks_another_reader_during_connect(monkeypatch):
    from memos.project_dbs.pool import ProjectConnectionPool

    driver = pytest.importorskip("psycopg2")
    started, release = Event(), Event()

    def connect(**kwargs):
        if held:
            started.set()
            release.wait(3)
        conn = Mock(closed=False)
        conn.info.transaction_status = 0
        return conn

    held = []
    monkeypatch.setattr(driver, "connect", connect)
    pool = ProjectConnectionPool(minconn=1, maxconn=2)
    held.append(pool.getconn())
    with ThreadPoolExecutor(2) as workers:
        try:
            reader = workers.submit(pool.getconn)
            assert started.wait(1)
            workers.submit(pool.putconn, held[0]).result(timeout=0.5)
            assert reader.result(timeout=0.5) is held[0]
            pool.putconn(held[0])
        finally:
            release.set()
            pool.closeall()


def test_deadline_bounds_physical_connect_and_does_not_leak(monkeypatch):
    from memos.project_dbs.pool import ProjectConnectionPool, db_deadline

    driver = pytest.importorskip("psycopg2")
    gate = Event()
    conn = Mock(closed=False)
    conn.info.transaction_status = 0

    def delayed(**kwargs):
        gate.wait(2)
        return conn

    monkeypatch.setattr(driver, "connect", delayed)
    pool = ProjectConnectionPool(minconn=0, maxconn=1)
    try:
        start = monotonic()
        with db_deadline(start + 0.03), pytest.raises(TimeoutError):
            pool.getconn()
        assert monotonic() - start < 0.5
        gate.set()
        with db_deadline(monotonic() + 1):
            assert pool.getconn() is conn
        pool.putconn(conn)
    finally:
        gate.set()
        pool.closeall()
    conn.close.assert_called_once()


def test_nested_statement_budget_preserves_outer_limit():
    from memos.project_dbs.pool import db_deadline, statement_ms

    assert statement_ms(None) is None
    with db_deadline(monotonic() + 0.2):
        assert 0 < statement_ms(None) <= 200
        with db_deadline(monotonic() + 5):
            assert 0 < statement_ms(500) <= 200
            assert statement_ms(0.3) == 1
        with db_deadline(monotonic() - 1), pytest.raises(TimeoutError):
            statement_ms(240)
    assert statement_ms(240) == 240


def test_pool_closes_dirty_connections_and_retries_after_failure(monkeypatch):
    from memos.project_dbs.exceptions import ProjectDBError
    from memos.project_dbs.pool import ProjectConnectionPool, db_deadline

    driver = pytest.importorskip("psycopg2")
    dirty, healthy = Mock(closed=False), Mock(closed=False)
    dirty.info.transaction_status = 2
    healthy.info.transaction_status = 0
    monkeypatch.setattr(driver, "connect", Mock(side_effect=[dirty, OSError("down"), healthy]))
    pool = ProjectConnectionPool(minconn=1, maxconn=1)
    try:
        with db_deadline(monotonic() + 1):
            pool.putconn(pool.getconn())
            dirty.close.assert_called_once()
            with pytest.raises(ProjectDBError):
                pool.getconn()
            assert pool.getconn() is healthy
            pool.putconn(healthy)
    finally:
        pool.closeall()
    healthy.close.assert_called_once()


def test_one_failed_connect_does_not_fail_all_concurrent_readers(monkeypatch):
    from concurrent.futures import FIRST_COMPLETED, wait
    from threading import Barrier

    from memos.project_dbs.exceptions import ProjectDBError
    from memos.project_dbs.pool import ProjectConnectionPool

    driver = pytest.importorskip("psycopg2")
    both, release = Barrier(2), Event()
    good = Mock(closed=False)
    good.info.transaction_status = 0

    def connect(**kwargs):
        if both.wait(2) == 0:
            raise OSError
        release.wait(2)
        return good

    monkeypatch.setattr(driver, "connect", connect)
    pool = ProjectConnectionPool(minconn=0, maxconn=2)
    with ThreadPoolExecutor(2) as workers:
        tasks = [workers.submit(pool.getconn) for _ in range(2)]
        try:
            done, _ = wait(tasks, timeout=1, return_when=FIRST_COMPLETED)
            assert done and isinstance(next(iter(done)).exception(), ProjectDBError)
            assert len(wait(tasks, timeout=0.05).done) == 1
            release.set()
            wait(tasks, timeout=1)
            assert [f.result() for f in tasks if not f.exception(timeout=1)] == [good]
            pool.putconn(good)
        finally:
            release.set()
            pool.closeall()


def test_shared_pool_rejects_duplicate_returns_and_bounds_wait(monkeypatch):
    from memos.project_dbs.exceptions import ProjectDBError
    from memos.project_dbs.pool import ProjectConnectionPool

    driver = pytest.importorskip("psycopg2")
    conn = Mock(closed=False)
    conn.info.transaction_status = 0
    monkeypatch.setattr(driver, "connect", Mock(return_value=conn))
    pool = ProjectConnectionPool(minconn=1, maxconn=1, wait_timeout=0.03)
    try:
        pool.putconn(pool.getconn())
        with pytest.raises(ProjectDBError):
            pool.putconn(conn)
        assert pool.getconn() is conn
        with pytest.raises(TimeoutError):
            pool.getconn()
        pool.putconn(conn)
        conn.close.assert_not_called()
    finally:
        pool.closeall()


@pytest.fixture
def single_slot(monkeypatch):
    from memos.project_dbs.pool import ProjectConnectionPool

    driver = pytest.importorskip("psycopg2")
    conn = Mock(closed=False)
    conn.info.transaction_status = 0
    monkeypatch.setattr(driver, "connect", Mock(return_value=conn))
    pool = ProjectConnectionPool(1, 1, wait_timeout=0.02)
    try:
        yield pool, pool.getconn()
    finally:
        pool.closeall()


def test_capacity_wait_wakes_on_checkin_after_multiple_normal_timeouts(single_slot):
    from memos.project_dbs.pool import checkout, wait_for_capacity

    pool, held = single_slot
    waiting = Event()

    def acquire():
        with wait_for_capacity(2):
            waiting.set()
            return checkout(pool)

    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(acquire)
        assert waiting.wait(1)
        # The context must not change callers in another thread.
        for _ in range(3):
            with pytest.raises(TimeoutError):
                checkout(pool)
        assert not future.done()
        pool.putconn(held)
        assert future.result(timeout=1) is held
        pool.putconn(held)


def test_capacity_timeout_bounds_nested_wait_and_resets_on_exit(single_slot):
    from memos.project_dbs.exceptions import PoolCapacityError
    from memos.project_dbs.pool import checkout, wait_for_capacity

    pool, held = single_slot
    started = monotonic()
    with wait_for_capacity(0.08), wait_for_capacity(2), pytest.raises(PoolCapacityError):
        checkout(pool)
    assert 0.06 < monotonic() - started < 0.8
    with pytest.raises(TimeoutError) as caught:
        checkout(pool)
    assert not isinstance(caught.value, PoolCapacityError)
    pool.putconn(held)
    assert checkout(pool) is held


def test_outer_db_deadline_wins_over_capacity_budget(single_slot):
    from memos.project_dbs.exceptions import PoolCapacityError
    from memos.project_dbs.pool import checkout, db_deadline, wait_for_capacity

    pool, _ = single_slot
    with (
        db_deadline(monotonic() + 0.04),
        wait_for_capacity(1),
        pytest.raises(TimeoutError) as caught,
    ):
        checkout(pool)
    assert not isinstance(caught.value, PoolCapacityError)


def test_closing_a_busy_pool_releases_waiters(single_slot):
    from memos.project_dbs.exceptions import ProjectDBError
    from memos.project_dbs.pool import checkout, wait_for_capacity

    pool, _ = single_slot
    started = Event()

    def acquire():
        with wait_for_capacity(2):
            started.set()
            return checkout(pool)

    with ThreadPoolExecutor(1) as workers:
        future = workers.submit(acquire)
        assert started.wait(1)
        pool.closeall()
        with pytest.raises(ProjectDBError, match="closed"):
            future.result(timeout=0.5)


def test_physical_connect_failure_does_not_use_capacity_retries(monkeypatch):
    from memos.project_dbs.exceptions import ProjectDBError
    from memos.project_dbs.pool import ProjectConnectionPool, checkout, wait_for_capacity

    driver = pytest.importorskip("psycopg2")
    monkeypatch.setattr(driver, "connect", Mock(side_effect=OSError("unavailable")))
    pool = ProjectConnectionPool(0, 1)
    try:
        with wait_for_capacity(1), pytest.raises(ProjectDBError, match="connection failed"):
            checkout(pool)
        driver.connect.assert_called_once()
    finally:
        pool.closeall()


def test_legacy_pool_only_retries_checkout_exhaustion():
    from memos.project_dbs.pool import checkout, wait_for_capacity

    driver = pytest.importorskip("psycopg2.pool")
    pool = Mock()
    held = object()
    busy = driver.PoolError("connection pool exhausted")
    pool.getconn.side_effect = [busy, busy, held, driver.PoolError("connection pool is closed")]
    with wait_for_capacity(1):
        assert checkout(pool) is held
        with pytest.raises(driver.PoolError, match="closed"):
            checkout(pool)
    assert pool.getconn.call_count == 4


def test_legacy_pool_has_a_bounded_backoff():
    from memos.project_dbs.exceptions import PoolCapacityError
    from memos.project_dbs.pool import checkout, wait_for_capacity

    driver = pytest.importorskip("psycopg2.pool")
    pool = Mock()
    pool.getconn.side_effect = driver.PoolError("connection pool exhausted")
    start = monotonic()
    with wait_for_capacity(0.05), pytest.raises(PoolCapacityError):
        checkout(pool)
    assert 0.04 < monotonic() - start < 0.5
    assert 1 <= pool.getconn.call_count <= 5


def test_only_canonical_capacity_errors_are_retryable():
    from memos.project_dbs.exceptions import PoolCapacityError
    from memos.project_dbs.pool import is_pool_busy

    driver = pytest.importorskip("psycopg2.pool")
    assert is_pool_busy(PoolCapacityError("busy"))
    assert is_pool_busy(driver.PoolError("connection pool exhausted"))
    assert not is_pool_busy(driver.PoolError("connection pool is closed"))
    assert not is_pool_busy(TimeoutError("connection pool exhausted"))
    assert not is_pool_busy(OSError("connection pool exhausted"))


def test_connect_timeout_is_not_extended_when_no_slot_is_borrowed(monkeypatch):
    from memos.project_dbs.exceptions import PoolCapacityError
    from memos.project_dbs.pool import ProjectConnectionPool, checkout, wait_for_capacity

    driver = pytest.importorskip("psycopg2")
    release = Event()
    monkeypatch.setattr(driver, "connect", lambda: release.wait(1) and Mock())
    pool = ProjectConnectionPool(0, 1, wait_timeout=0.04)
    try:
        with wait_for_capacity(2), pytest.raises(TimeoutError) as caught:
            checkout(pool)
        assert not isinstance(caught.value, PoolCapacityError)
    finally:
        release.set()
        pool.closeall()


def test_optional_reads_leave_capacity_for_primary_channels(monkeypatch):
    from memos.project_dbs.pool import ProjectConnectionPool

    driver = pytest.importorskip("psycopg2")

    def connect(**kwargs):
        conn = Mock(closed=False)
        conn.info.transaction_status = 0
        return conn

    monkeypatch.setattr(driver, "connect", connect)
    pool = ProjectConnectionPool(minconn=8, maxconn=8)
    try:
        checked_out = [pool.getconn() for _ in range(5)]
        assert pool.has_spare_capacity()
        checked_out.append(pool.getconn())
        assert not pool.has_spare_capacity()
        for conn in checked_out:
            pool.putconn(conn)
    finally:
        pool.closeall()


def test_search_reuses_burst_connections_then_shrinks_to_minimum(monkeypatch):
    from memos.project_dbs.pool import ProjectConnectionPool, db_context

    driver = pytest.importorskip("psycopg2")
    shrunk = Event()

    def connect():
        conn = Mock(closed=False)
        conn.info.transaction_status = 0
        conn.close.side_effect = shrunk.set
        return conn

    monkeypatch.setattr(driver, "connect", Mock(side_effect=connect))
    pool = ProjectConnectionPool(1, 2)
    pool._burst_idle_seconds = 0.10
    try:
        with db_context("search_project"):
            a, b = pool.getconn(), pool.getconn()
            pool.putconn(a)
            pool.putconn(b)
            assert not shrunk.is_set()
            borrowed = pool.getconn()
            assert {borrowed, pool.getconn()} == {a, b}
            assert driver.connect.call_count == 2
            pool.putconn(a)
            pool.putconn(b)
            assert shrunk.wait(2)
            assert len(pool._connections) == 1
            assert a.close.call_count + b.close.call_count == 1
    finally:
        pool.closeall()
    a.close.assert_called_once()
    b.close.assert_called_once()
