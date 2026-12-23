from concurrent.futures import ThreadPoolExecutor

import pytest

from memos.project_memory.config import S4Settings
from memos.project_memory.entry_quota import RetryQuota


def test_floor_overdraft_window_and_limit():
    clock = [0]
    q = RetryQuota(S4Settings(), lambda: clock[0])
    assert q.admit([0] * 10)
    assert all(q.admit([n]) for n in [1, 2, 3])
    assert not q.admit([4])
    assert q.admit([0] * 40)
    assert q.admit([4, 5])
    assert not q.admit([6])
    clock[0] += 601
    assert not q.admit([4])
    assert q.admit([0] * 100)
    assert q.admit([10])
    assert not q.admit([11])


def test_one_shared_process_quota_is_atomic():
    q = RetryQuota(S4Settings())
    q.admit([0] * 100)
    with ThreadPoolExecutor(20) as pool:
        assert sum(pool.map(q.admit, [[4]] * 100)) == 10
    assert not RetryQuota(S4Settings()).admit([4])


def test_config_validation(monkeypatch):
    prefix = "PROJECT_MEMORY_ADD_S4_"
    monkeypatch.setenv(prefix + "RETRY_RATIO", "0.05")
    assert S4Settings.from_env().retry_ratio == 0.05
    for key, value in [
        ("MAX_RETRIES", "2"),
        ("WINDOW_SECONDS", "0"),
        ("RETRY_RATIO", "nan"),
        ("QUEUE_SIZE", "-1"),
        ("WAIT_MIN_SECONDS", "7"),
    ]:
        with monkeypatch.context() as m:
            m.setenv(prefix + key, value)
            with pytest.raises(ValueError):
                S4Settings.from_env()
