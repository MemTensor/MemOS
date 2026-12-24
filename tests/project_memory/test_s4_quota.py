from concurrent.futures import ThreadPoolExecutor

import pytest

from memos.project_memory.config import S4Settings
from memos.project_memory.entry_quota import RetryQuota


def test_ratios_warn_but_account_for_all_work(caplog):
    clock = [0]
    q = RetryQuota(S4Settings(), lambda: clock[0])
    q.record([0] * 10, "ep")
    q.record([1, 2, 3], "ep")
    assert not caplog.records
    q.record([4], "ep")
    assert "event=s4_retry_ratio" in caplog.text
    clock[0] += 601
    caplog.clear()
    q.record([0] * 100 + [4, 5], "ep")
    assert not caplog.records
    q.record([11], "ep")
    assert "event=s4_retry_limit" in caplog.text
    assert (q._first, q._retries) == (100, 3)


def test_one_shared_process_quota_is_atomic():
    q = RetryQuota(S4Settings())
    q.record([0] * 100, "ep")
    with ThreadPoolExecutor(20) as pool:
        list(pool.map(lambda n: q.record([4], str(n)), range(100)))
    assert (q._first, q._retries) == (100, 100)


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
