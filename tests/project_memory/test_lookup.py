"""Budgets for the project GET adapter, without a live database."""

import asyncio

from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from fastapi import HTTPException

from memos.api.handlers import project_retrieval as handler
from memos.project_dbs.pool import remaining_seconds


def _lookup(read):
    service = SimpleNamespace(store=SimpleNamespace(get=read))
    request = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(project_retrieval=service)))
    return asyncio.run(handler.get_project(request, "topic_example"))


@pytest.mark.parametrize(
    ("configured", "milliseconds"),
    [(None, 1500), ("300", 300), ("", 1500), ("invalid", 1500), ("0", 1500), ("-1", 1500)],
)
def test_lookup_deadline_reaches_worker_and_resets(monkeypatch, configured, milliseconds):
    monkeypatch.delenv("PROJECT_MEMORY_GET_TIMEOUT_MS", raising=False)
    if configured is not None:
        monkeypatch.setenv("PROJECT_MEMORY_GET_TIMEOUT_MS", configured)
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "2")
    deadlines = []

    def read(*args):
        deadlines.append(remaining_seconds())
        return {"kind": "topic", "id": "sample"}

    assert _lookup(read)["data"] == {"id": "sample"}
    assert deadlines[0] == pytest.approx(2 * milliseconds / 1000, abs=0.12)
    assert remaining_seconds() is None


def test_queued_lookup_expires_before_checkout(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_GET_TIMEOUT_MS", "40")
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", "1")
    read = Mock(return_value=None)

    async def queued(fn, *args, **kwargs):
        await asyncio.sleep(0.12)
        return fn(*args, **kwargs)

    with patch.object(asyncio, "to_thread", queued), pytest.raises(HTTPException) as error:
        _lookup(read)
    assert error.value.status_code == 500
    read.assert_not_called()
    assert remaining_seconds() is None


@pytest.mark.parametrize("invalid_scale", ["oops", "0", "nan", "inf", "-1"])
def test_invalid_scale_never_disables_lookup_timeout(monkeypatch, invalid_scale):
    from memos.project_memory.views import lookup_timeout

    monkeypatch.setenv("PROJECT_MEMORY_GET_TIMEOUT_MS", "900")
    monkeypatch.setenv("MEMOS_PROJECT_RETRIEVAL_TIME_SCALE", invalid_scale)
    assert lookup_timeout() == 0.9


def test_each_lookup_statement_uses_only_the_remaining_time():
    from memos.project_dbs.lookup import execute_lookup, lookup_budget
    from memos.project_dbs.pool import db_deadline

    cur = Mock()
    with patch("memos.project_dbs.pool.monotonic") as clock:
        clock.return_value = 10
        with db_deadline(11), lookup_budget(1.5):
            execute_lookup(cur, "SELECT %s", (1,))
            clock.return_value = 10.75
            execute_lookup(cur, "SELECT %s", (2,))
            clock.return_value = 11
            with pytest.raises(TimeoutError):
                execute_lookup(cur, "SELECT %s", (3,))
    assert [call.args[1] for call in cur.execute.call_args_list] == [("1000ms", 1), ("250ms", 2)]
    assert remaining_seconds() is None
    execute_lookup(cur, "SELECT %s", (4,))
    cur.execute.assert_called_with("SELECT %s", (4,))
