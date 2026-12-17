import json

import pytest

from memos.project_memory.extract.common import _input_rows, _windows


def _size(value):
    return len(json.dumps(value, ensure_ascii=False, separators=(",", ":")))


@pytest.mark.parametrize("extra", [0, 1])
def test_window_accounts_for_envelope_and_commas_at_exact_json_boundary(extra):
    messages = [
        {
            "message_id": str(i),
            "message_seq": i,
            "turn_id": str(i),
            "role": "user",
            "content": '中"\n',
        }
        for i in range(5)
    ]
    rows = _input_rows(messages, [])
    rows[-1]["content"] += "x" * (600 - _size([[], rows]) + extra)
    windows = _windows(rows, messages, 300)
    assert [len(w) for w in windows] == ([4, 1] if extra else [5])
    assert all(_size([[], w]) <= 600 for w in windows)


def test_short_tail_keeps_turns_intact_and_isolates_oversized_turn():
    messages = [
        {"message_id": str(i), "message_seq": i, "turn_id": t, "role": "user", "content": "x" * n}
        for i, (t, n) in enumerate([("a", 400), ("b", 400), ("c", 500), ("c", 300), ("d", 80)])
    ]
    rows = _input_rows(messages, [])
    windows = _windows(rows, messages, 300)
    assert windows == [rows[:1], rows[1:2], rows[2:4], rows[4:]]
