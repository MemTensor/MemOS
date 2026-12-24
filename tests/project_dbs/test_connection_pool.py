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
