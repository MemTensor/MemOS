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


def test_extract_schedules_independent_windows_only_once_without_new_judges():
    from memos.project_memory.add_extraction import extract_episode
    from tests.project_memory.test_add_extraction import GateJudge

    messages = [msg(str(i), "user", "x" * 165, i) for i in range(1, 4)]
    messages.insert(1, msg("t", "tool", "log" * 500, 1))
    messages.insert(2, msg("a", "assistant", "<experience_note>private</experience_note>", 1))
    hub = GateJudge({"drafts": [], "episode_summary": "正文"}, lambda *args: {})
    states = []
    result = extract_episode(hub, {"id": "e"}, messages, input_budget=240, on_window=states.append)
    decision = hub.inputs("episode.extract.decision")
    timeline = sorted(hub.inputs("episode.extract.timeline"), key=lambda i: i["window"]["index"])
    full = hub.inputs("episode.summary")
    assert "briefing" not in full[0] and "briefing" in full[1]
    assert hub.inputs("episode.extract.experience") == [
        {
            **{key: value for key, value in window.items() if key != "briefing"},
            "prior": [],
            **({"previous_summary": ""} if index == 0 else {}),
            "user_language_sample": "x" * 120,
        }
        for index, window in enumerate(full)
    ]
    assert result["windows_done"] == len(full) == 2
    assert [s for s, _, _ in hub.asked] == [
        "episode.chatter"
    ]  # The other window has a tool result.
    assert len(hub.calls) == 8
    assert [[r["id"] for r in i["episode"]] for i in decision] == [["1"], ["2", "3"]]
    assert [[r["id"] for r in i["episode"]] for i in timeline] == [["1", "2"], ["3"]]
    assert all("experience_notes" not in i and "private" not in str(i) for i in decision + timeline)
    assert all("anchors" not in i for i in timeline)
    assert [i["window"]["index"] for i in timeline] == [1, 2]
    assert "experience_notes" in full[0]
    assert "t" in result["input_truncations"]
    assert "t" not in states[-1]["reading"]["clipped"]["decision"]


def test_merged_reading_window_is_not_skipped_when_only_last_full_window_is_chatter():
    from memos.project_memory.add_extraction import extract_episode
    from memos.project_memory.judge import Answer
    from tests.project_memory.test_add_extraction import GateJudge

    messages = [
        msg("u", "user", "use CSV"),
        msg("t", "tool", "x" * 900),
        msg("v", "user", "thanks", 2),
    ]

    def decide(scope, state, questions):
        return {
            "chatter": Answer(
                "chatter", "yes" if state["messages"][0]["content"] == "thanks" else "no"
            )
        }

    hub = GateJudge({"drafts": [], "episode_summary": "CSV"}, decide)
    extract_episode(hub, {"id": "e"}, messages, input_budget=200)
    assert len(hub.asked) == 1 and hub.asked[0][1]["messages"][0]["content"] == "thanks"
    assert len(hub.inputs("episode.summary")) == 1
    assert len(hub.inputs("episode.extract.experience")) == 1
    (window,) = hub.inputs("episode.extract.decision")
    assert [r["id"] for r in window["episode"]] == ["u", "v"]
    assert "running_summary" not in window


def test_cross_window_primary_evidence_is_rejected_but_prior_can_support_adoption():
    from memos.project_memory.add_extraction import extract_episode
    from tests.project_memory.test_add_extraction import Writer

    proposal = "方案 B 是统一使用 CSV。"
    messages = [
        msg("u", "user", "x" * 410),
        msg("a", "assistant", proposal),
        msg("v", "user", "就按 B 来。", 2),
    ]
    good = {
        "kind": "decision",
        "message_id": "v",
        "quote": "就按 B 来。",
        "content": "统一使用 CSV。",
        "origin": "adopted",
        "context": [{"message_id": "a", "quote": proposal}],
    }
    other = {"kind": "decision", "message_id": "u", "quote": "x" * 30, "content": "x" * 30}
    hub = Writer(
        {"drafts": [], "episode_summary": "CSV"},
        {"drafts": [good, other], "episode_summary": "CSV"},
    )
    result = extract_episode(hub, {"id": "e"}, messages, input_budget=256, entry_types={"decision"})
    assert [d["origin"] for d in result["drafts"]] == ["adopted"]
    assert result["drafts"][0]["context_refs"][0]["message_id"] == "a"
    assert any(n["reason"] == "message_not_in_window" for n in result["draft_notes"])


def test_parallel_timeline_windows_return_drafts_in_source_order():
    import time

    from memos.project_memory.add_extraction import extract_episode
    from tests.project_memory.test_add_extraction import Writer

    class Delayed(Writer):
        def write(self, scope, prompt, inputs):
            if scope == "episode.summary":
                return {"episode_summary": "已提交"}
            if inputs["window"]["index"] == 1:
                time.sleep(0.08)
            return {
                "drafts": [
                    {
                        "kind": "timeline",
                        "message_id": r["id"],
                        "quote": r["content"][:6],
                        "content": r["content"][:6],
                    }
                    for r in inputs["episode"]
                ]
            }

    messages = [
        msg(str(i), "user", name + "已提交。" + "x" * 159, i)
        for i, name in enumerate(["项目", "订单", "服务"], 1)
    ]
    messages.insert(1, msg("t", "tool", "x" * 900))
    result = extract_episode(
        Delayed({}), {"id": "e"}, messages, input_budget=240, entry_types={"timeline"}
    )
    assert [d["source_refs"][0]["message_id"] for d in result["drafts"]] == ["1", "2", "3"]


def test_dense_prose_keeps_the_decision_and_its_exception_together():
    rule = "生产环境超时统一改为 30 秒。离线任务仍用 10 秒。"
    text = "这是一段背景说明。" * 450 + rule + "额外的说明文字。" * 450
    (window,) = reading.plan("decision", [msg("u", "user", text)], [], 320)
    assert rule in window.rows[0]["content"]
    assert reading._json_size([window.prior, window.rows]) <= 640


def test_markdown_status_bullets_are_not_treated_as_a_diff():
    report = "- 订单接口已发布。\n- 仅在预发，生产尚未部署。"
    text = "- background\n" * 350 + report + "\n" + "- pending\n" * 350
    (window,) = reading.plan("timeline", [msg("a", "assistant", text)], [], 320)
    assert report in window.rows[0]["content"]


def test_cross_window_prior_preserves_a_proposal_in_the_middle():
    proposal = "方案 B 是统一使用 CSV。"
    text = "一般说明。" * 40 + proposal + "其余说明。" * 40
    (first, last) = reading.plan(
        "decision",
        [msg("a", "assistant", text), msg("u", "user", "就按 B 来。" + "x" * 210, 2)],
        [],
        290,
    )
    assert first.rows[0]["content"] == text
    assert proposal in last.prior[0]["content"]
    assert reading._json_size([last.prior, last.rows]) <= 580


def test_explicitly_referenced_config_outlives_ordinary_background():
    config = '{"timeout":30,"fields":"' + "x" * 650 + '"}'
    user = msg("u", "user", "统一采用附件配置。", attachments=[{"status": "done", "text": config}])
    agent = msg("a", "assistant", "我先检查一下。" * 80)
    (window,) = reading.plan("decision", [user, agent], [], 570)
    assert window.rows[0]["attachments"][0]["text"] == config
    assert window.clipped == ["a"]


def test_drop_unreferenced_attachments_before_violating_the_budget():
    user = msg(
        "u",
        "user",
        "生产超时改为 30 秒。",
        attachments=[{"status": "done", "text": "x" * 100} for _ in range(20)],
    )
    (window,) = reading.plan("decision", [user], [], 320)
    assert reading._json_size([window.prior, window.rows]) <= 640
    assert window.rows[0]["content"] == user["content"]
    assert window.clipped == ["u"]
