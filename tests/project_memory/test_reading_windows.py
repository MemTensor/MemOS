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


def test_timeline_packs_forward_and_keeps_intermediate_milestones():
    reports = ["PR 已提交。", "CI 失败，合并被阻塞。", "修复后 PR 已合并。"]
    messages = [
        msg(str(i), "assistant", report.ljust(165, "。"), i) for i, report in enumerate(reports, 1)
    ]
    windows = reading.plan("timeline", messages, [], 240)
    assert ids(windows) == [["1", "2"], ["3"]]
    assert [r["content"] for w in windows for r in w.rows] == [m["content"] for m in messages]


def test_timeline_does_not_lose_status_to_tools_or_user_background():
    result = "订单接口仅在预发上线，生产尚未发布。"
    body = "甲" * 9800 + result + "乙" * 9800
    messages = [
        msg("u", "user", "检查发布状态。"),
        *(msg(f"t{i}", "tool", "x" * 1000) for i in range(40)),
        msg("a", "assistant", body),
    ]
    (window,) = reading.plan("timeline", messages, [], 12000)
    assert window.rows[-1]["content"] == body
    messages[0]["content"] = "background " * 3000
    (window,) = reading.plan("timeline", messages, [], 12000)
    assert window.rows[-1]["content"] == body
    assert window.clipped == ["u"]


def test_timeline_prefers_member_results_to_repeated_agent_reports_and_diff():
    report = "PR merged in staging only. Production is still blocked."
    messages = [
        msg("u", "user", report + "\n" + "notes " * 50),
        msg("r1", "assistant", "PR 已提交。" + "a" * 200),
        msg("r2", "assistant", "PR 已提交。" + "a" * 200),
        msg("r3", "assistant", "diff --git a/x b/x\n" + "+ line\n" * 1000 + "服务已恢复。"),
    ]
    (window,) = reading.plan("timeline", messages, [], 550)
    assert "服务已恢复。" in window.rows[-1]["content"]
    assert window.rows[0]["content"] == messages[0]["content"]
    assert "r2" in window.clipped
    assert reading._json_size([window.prior, window.rows]) <= 1100
