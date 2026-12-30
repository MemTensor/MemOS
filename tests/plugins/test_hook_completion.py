import asyncio

from unittest.mock import Mock

import pytest

from memos.plugins import hooks


@pytest.mark.parametrize("async_handler", [False, True])
@pytest.mark.parametrize("intercepted", [False, True])
def test_completed_observes_final_result_once(monkeypatch, async_handler, intercepted) -> None:
    core = Mock(return_value="core")
    after = Mock(return_value="transformed")
    completed = Mock()

    @hooks.hookable("completion_test")
    def sync_call(self, request):
        return core(request)

    @hooks.hookable("completion_test")
    async def async_call(self, request):
        return core(request)

    monkeypatch.setitem(hooks._hooks, "completion_test.before", [lambda request: "prepared"])
    monkeypatch.setitem(
        hooks._hooks, "completion_test.intercept", [lambda request: [] if intercepted else None]
    )
    monkeypatch.setitem(hooks._hooks, "completion_test.after", [after])
    monkeypatch.setitem(hooks._hooks, "completion_test.completed", [completed])

    result = asyncio.run(async_call(None, "input")) if async_handler else sync_call(None, "input")
    if intercepted:
        core.assert_not_called()
        after.assert_not_called()
        assert result == []
    else:
        core.assert_called_once_with("prepared")
        after.assert_called_once_with(request="prepared", result="core")
        assert result == "transformed"

    completed.assert_called_once()
    assert completed.call_args.kwargs["request"] == "prepared"
    assert completed.call_args.kwargs["result"] == result
