from copy import deepcopy

from memos.project_memory.extract import reading


def msg(mid, role, content, turn=1, **extra):
    return {
        "message_id": mid,
        "role": role,
        "content": content,
        "turn_id": str(turn),
        "message_seq": turn,
        "origin_task_id": "task",
        "origin_user_id": "u",
        "chat_time": f"2026-12-01T12:00:{turn:02}+08:00",
        **extra,
    }


def test_reading_turns_drop_tool_traffic_and_notes_without_mutating_sources():
    calls = [{"function": {"name": "shell", "arguments": "x" * 1000}}]
    messages = [
        msg("m", "member", "使用附件", 2, role_name="Lin"),
        msg("a", "assistant", " ", 2, tool_calls=calls),
        msg("t", "tool", "x" * 30_000, 2),
        msg("n", "agent", "<experience_note>details</experience_note>", 2),
        msg(
            "s",
            "assistant",
            "结果。<experience_note>private</experience_note>",
            2,
            tool_calls=calls,
        ),
        msg("f", "user", "", attachments=[{"status": "done", "text": "spec"}]),
    ]
    original = deepcopy(messages)
    first, second = reading.reading_turns(messages)
    assert second == [
        {"id": "m", "role": "member", "content": "使用附件", "speaker": "Lin"},
        {"id": "s", "role": "assistant", "content": "结果。"},
    ]
    first[0]["attachments"][0]["text"] = "clipped"
    assert messages == original


def ids(plan):
    return [[row["id"] for row in window.rows] for window in plan]


def test_decision_packs_backwards_and_preserves_the_proposal_in_prior():
    messages = [msg(str(i), "user", "x" * 165, i) for i in range(1, 4)]
    assert ids(reading.plan("decision", messages, [], 240)) == [["1"], ["2", "3"]]
    proposal = "方案 B 是默认 10 秒，离线 60 秒。"
    turns = [
        msg("a", "user", "x" * 400),
        msg("b", "assistant", proposal),
        msg("c", "user", "按 B 来，离线改为 90 秒。", 2),
    ]
    first, last = reading.plan("decision", turns, [], 256)
    assert last.prior[-1]["content"] == proposal
    assert [r["id"] for r in last.rows] == ["c"]
    assert first.rows[-1]["content"] == proposal


def test_decision_has_no_half_window_cap_and_does_not_budget_tool_rows():
    text = "x" * 8000 + "生产改为 30 秒，离线仍用 10 秒。" + "y" * 8000
    messages = [
        msg("q", "user", text),
        msg("t", "tool", "z" * 30000),
        msg("a", "assistant", "收到"),
    ]
    (window,) = reading.plan("decision", messages, [], 12000)
    assert window.rows[0]["content"] == text
    assert not window.clipped


def test_decision_protects_referenced_json_and_conditions_inside_a_long_message():
    rule = '后续统一采用下面的配置。\n{"timeout":30,"retries":3}\n仅限生产，离线不变。'
    body = "INFO query returned data\n" * 150 + rule + "\n" + "|file|size|\n" * 300
    (window,) = reading.plan("decision", [msg("u", "user", body)], [], 300)
    assert rule in window.rows[0]["content"]
    assert window.clipped == ["u"]
    assert reading._json_size([window.prior, window.rows]) <= 600
