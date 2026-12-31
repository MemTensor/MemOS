import pytest

from memos.project_memory.add_limits import LengthSettings, count_units
from memos.project_memory.add_merge import attach_metadata, topic_metadata
from memos.project_memory.judge import ModelError


class Writer:
    """Answers each metadata call from a queue and keeps the inputs it was given."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.inputs = []
        self.prompts = []

    def write(self, scope, prompt, inputs=None):
        assert scope == "episode.metadata"
        self.prompts.append(prompt)
        self.inputs.append(inputs)
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _topic(decisions=3):
    return {
        "id": "topic-1",
        "topic_name": "导出重试",
        "decisions": [
            {"content": f"导出失败重试 {n} 次", "time": f"2026-11-0{n + 1}T00:00:00Z"}
            for n in range(decisions)
        ],
        "experiences": [],
        "timeline": [{"content": "已上线导出重试", "time": "2026-11-09T00:00:00Z"}],
    }


def _episodes(summary="导出失败后按退避重试", drafts=()):
    return [
        {
            "id": "episode-1",
            "episode_summary": summary,
            "drafts": [{"kind": kind, "content": content} for kind, content in drafts],
        }
    ]


def _changeset(decisions=3):
    return {"topics": [{"topic": _topic(decisions)}], "warnings": []}


LIMITS = LengthSettings(
    topic_summary=10, description_base=20, description_per_entry=5, description_cap=40
)


def _status(progress, approach="退避重试。"):
    return f"**Current approach**\n{approach}\n\n**Latest progress**\n- {progress}"


def _meta(writer, topic=None, episodes=None, limits=LIMITS):
    return topic_metadata(writer, topic or _topic(), episodes or _episodes(), limits)


def test_prompt_states_the_budget_that_grows_with_the_topic_and_the_drafts():
    writer = Writer({"summary": "导出重试", "description": _status("导出失败重试 2 次。")})
    metadata, warning = _meta(
        writer, episodes=_episodes(drafts=[("decision", "重试上限改为 5 次")])
    )
    assert "at most 10 units" in writer.prompts[0] and "at most 40 units" in writer.prompts[0]
    assert metadata["topic_description"] == _status("导出失败重试 2 次。") and warning is None


def test_an_overlong_answer_is_sent_back_to_be_compressed():
    long = _status(
        "导出功能已完成开发。联调时发现部分请求无法正常返回，目前仍在排查原因，暂停对外发布。"
    )
    writer = Writer(
        {"summary": "导出重试", "description": long},
        {"summary": "导出重试", "description": _status("导出失败重试 2 次。")},
    )
    metadata, warning = _meta(writer)
    assert writer.inputs[1]["previous_output"]["description"] == long
    assert writer.inputs[1]["previous_length"]["description"] == count_units(long)
    assert metadata["topic_description"] == _status("导出失败重试 2 次。") and warning is None


def test_a_still_overlong_answer_is_cut_at_a_sentence_with_a_warning():
    long = {
        "summary": "导出重试",
        "description": _status(
            "导出功能已完成开发。联调时发现部分请求无法正常返回，目前仍在排查原因，暂停对外发布。"
        ),
    }
    metadata, warning = _meta(Writer(long, ModelError("down")))
    description = metadata["topic_description"]
    assert description.endswith("。") and count_units(description) <= 35
    assert warning == "METADATA_TRUNCATED:topic-1"


def test_joint_validation_preserves_only_grounded_fields():
    invented = {"summary": "改进导出", "description": _status("重试 99 次")}
    metadata, warning = _meta(Writer(invented, invented))
    assert metadata == {"topic_summary": "改进导出", "topic_description": "导出重试"}
    assert warning == "METADATA_FALLBACK:topic-1"


def test_strip_explicit_plans_without_retrying_or_counting_them_against_storage():
    for heading in ["**后续计划**", "<plan_prefix>", "Next steps:", "**Future plans**"]:
        writer = Writer(
            {
                "summary": "导出重试",
                "description": _status("灰度通过。")
                + "\n\n"
                + heading
                + "\n- 上线导出重试 99 次。" * 50,
            }
        )
        metadata, warning = _meta(writer)
        assert metadata["topic_description"] == _status("灰度通过。")
        assert warning is None and len(writer.inputs) == 1


def test_previous_description_does_not_reintroduce_a_plan_on_model_failure():
    status = _status("等待审批。", "按计划任务触发导出。")
    topic = dict(_topic(), topic_description=status + "\n\n**后续计划**\n- 周一发布。")
    writer = Writer(ModelError("down"), ModelError("down"))
    metadata, warning = _meta(writer, topic)
    assert warning == "METADATA_FALLBACK:topic-1"
    assert metadata["topic_description"] == status
    assert [inputs["previous_description"] for inputs in writer.inputs] == [status, status]
    assert topic["topic_description"].endswith("周一发布。")


def _contested_topic():
    decision = {
        "content": "月报金额改为从 amount 列读取",
        "time": "2026-11-05T00:00:00Z",
        "user_ids": ["u1"],
        "user_labels": {"u1": "林工", "u2": "周工"},
        "conflicts": [
            {"content": "月报金额继续从 journal 正文提取", "user_ids": ["u2"]},
        ],
    }
    topic = {
        "id": "topic-2",
        "topic_name": "ledger 月报",
        "decisions": [decision, {"content": "月报按 UTC 统计", "time": "2026-11-01T00:00:00Z"}],
        "experiences": [],
        "timeline": [],
    }
    return topic


def test_a_decision_is_stated_as_its_conclusion_only():
    """Single user: no undecided sides; legacy conflict rows are not facts for the overview."""
    writer = Writer(
        {
            "summary": "ledger 月报",
            "description": _status("规则已确定。", "月报金额从 amount 列读取。"),
        }
    )
    _meta(writer, _contested_topic(), _episodes())
    facts = writer.inputs[0]["evidence"]["decisions"]
    assert facts[:2] == ["月报金额改为从 amount 列读取", "月报按 UTC 统计"]
    assert not any("journal 正文" in fact for fact in facts)
    assert "undecided" not in writer.prompts[0]


def test_the_episode_summary_and_drafts_reach_the_prompt_separately():
    writer = Writer({"summary": "导出重试", "description": _status("已上线导出重试。")})
    _meta(
        writer,
        episodes=_episodes(drafts=[("timeline", "重试上限 5 次"), ("decision", "按 2 的幂退避")]),
    )
    inputs = writer.inputs[0]
    assert inputs["episode_summaries"] == ["导出失败后按退避重试"]
    assert inputs["evidence"]["drafts"] == ["重试上限 5 次", "按 2 的幂退避"]
    assert "已上线导出重试" in inputs["evidence"]["timeline"]
    assert "Drafts alone cannot prove adoption" in writer.prompts[0]


def test_attach_metadata_writes_into_the_plan_and_collects_warnings():
    topic = _topic()
    plan = {"assignments": [{"topic": topic, "episodes": _episodes()}], "warnings": []}
    writer = Writer({"summary": "导出重试", "description": _status("已上线导出重试。")})
    out = attach_metadata(writer, plan)
    assert out["assignments"][0]["metadata"] == {
        "topic_summary": "导出重试",
        "topic_description": _status("已上线导出重试。"),
    }
    assert out["warnings"] == []
    writer = Writer(ModelError("down"), ModelError("down"))
    fallback = attach_metadata(writer, plan)
    assert fallback["warnings"] == ["METADATA_FALLBACK:topic-1"]
    assert fallback["assignments"][0]["metadata"] == {
        "topic_summary": "导出重试",
        "topic_description": "导出重试",
    }


def test_metadata_prompt_separates_stable_goal_from_incoming_changes():
    writer = Writer({"summary": "设置重试策略", "description": _status("策略已确定。")})
    _meta(writer, episodes=_episodes("撤销固定间隔，改用退避"))
    (prompt,) = writer.prompts
    assert "goal that holds across versions" in prompt
    assert "evidence.decisions" in prompt and "newer confirmed change" in prompt
    assert "explicit revocation" in prompt and "does not prove deployment" in prompt
    assert "Shorten only fields over the limit" in prompt
    assert "80 units" not in prompt and "400 units" not in prompt
    assert "at most 10 units" in prompt and "at most 35 units" in prompt


def test_first_attempt_and_retry_prioritize_confirmed_changes_without_a_new_entry():
    topic = dict(
        _topic(0),
        topic_description=_status("已确定。", "导出最多重试 7 次。"),
        last_chat_time="2026-11-09",
        decisions=[{"content": "导出最多重试 7 次。"}],
        timeline=[{"content": "重试 7 次。"}],
    )
    episode = dict(_episodes("正式确定导出最多重试 3 次。")[0], last_chat_time="2026-11-10")
    writer = Writer({}, {"summary": "改进导出", "description": _status("已确定。", "重试 3 次。")})
    topic_metadata(writer, topic, [episode])
    first, retry = writer.inputs
    for inputs in (first, retry):
        assert inputs["episode_summaries"] == [episode["episode_summary"]]
        assert inputs["evidence"]["decisions"] == ["导出最多重试 7 次。"]
        assert inputs["evidence"]["drafts"] == []
        assert "latest confirmed" in inputs["briefing"]
        assert "even if stored decisions" in inputs["briefing"]


def test_scope_check_precedes_recency_when_a_new_report_only_affects_testing():
    topic = dict(
        _topic(0),
        topic_name="生产导出并发限制",
        topic_description=_status("已确认。", "生产并发上限 30。"),
        last_chat_time="2026-11-09",
    )
    episode = dict(_episodes("压测环境并发上限改为 70。")[0], last_chat_time="2026-11-10")
    writer = Writer({"summary": "限制导出并发", "description": topic["topic_description"]})
    topic_metadata(writer, topic, [episode])
    (inputs,) = writer.inputs
    assert inputs["previous_description"] == topic["topic_description"]
    reminder = inputs["briefing"]
    assert "keep the existing rule" in reminder
    assert reminder.index("Check scope") < reminder.index("latest confirmed")


def test_equal_chat_times_cannot_break_a_tie_between_conflicting_summaries():
    episodes = [
        {"episode_summary": "导出重试 7 次。", "last_chat_time": "2026-11-10T08:00:00+08:00"},
        {"episode_summary": "导出重试 3 次。", "last_chat_time": "2026-11-10T00:00:00Z"},
    ]
    writer = Writer({"summary": "改进导出", "description": _status("次数待确认。")})
    topic_metadata(writer, _topic(0), episodes)
    (inputs,) = writer.inputs
    assert inputs["episode_summaries"] == [ep["episode_summary"] for ep in episodes]
    assert "neither value is authoritative" in inputs["briefing"]
    assert "do not pick a winner" in writer.prompts[0]


def test_backfill_and_empty_summaries_cannot_displace_the_newest_visible_update():
    topic = dict(_topic(), last_chat_time="2026-11-10", topic_description="已暂停。")
    episodes = [
        {"episode_summary": "恢复导出。", "last_chat_time": "2026-11-12"},
        {"episode_summary": "开始开发。", "last_chat_time": "2026-11-01"},
        {"episode_summary": "", "last_chat_time": "2026-11-13"},
        {"episode_summary": "开始联调。", "last_chat_time": "2026-11-11"},
    ]
    writer = Writer({"summary": "改进导出", "description": _status("恢复导出。")})
    topic_metadata(writer, topic, episodes)
    (inputs,) = writer.inputs
    assert inputs["episode_summaries"] == ["开始联调。", "[latest] 恢复导出。"]
    assert inputs["evidence"]["backfill"] == ["开始开发。"]


def test_overview_orders_episodes_and_separates_history_from_status():
    topic = _topic()
    topic.update(topic_summary="改进导出，减少中断。", topic_description="等待联调。")
    topic["decisions"][0]["history"] = [{"content": "旧策略已废弃"}]
    ep = _episodes("联调完成。", [("decision", "尝试缓存")])[0]
    ep["last_chat_time"] = "2026-11-12"
    earlier = dict(ep, id="earlier", last_chat_time="2026-11-11", episode_summary="开始联调。")
    writer = Writer({"summary": topic["topic_summary"], "description": _status("联调完成。")})
    out, warning = _meta(writer, topic, [ep, earlier])
    assert warning is None and out["topic_description"] == _status("联调完成。")
    assert out["topic_summary"] == topic["topic_summary"]
    (inputs,) = writer.inputs
    assert inputs["previous_description"] == "等待联调。"
    assert inputs["previous_summary"] == topic["topic_summary"]
    assert inputs["episode_summaries"] == ["开始联调。", "[latest] 联调完成。"]
    assert inputs["evidence"]["history"] == ["旧策略已废弃"]
    assert "旧策略已废弃" not in inputs["evidence"]["decisions"]


def test_tiny_budget_prioritizes_latest_episode_over_details():
    topic = dict(_topic(), topic_description="早期进展" * 50)
    episodes = [{"episode_summary": "旧" * 100}, {"episode_summary": "已经暂停。"}]
    writer = Writer({"summary": "优化导出", "description": _status("已经暂停。")})
    _meta(writer, topic, episodes, LengthSettings(metadata_input=8))
    assert "已经暂停。" in writer.inputs[0]["episode_summaries"]
    assert "simultaneous or undated" in writer.inputs[0]["briefing"]


def test_failed_refresh_keeps_both_existing_fields_when_retry_returns_nothing():
    old = {"topic_summary": "优化导出，减少中断", "topic_description": "等待联调。"}
    broken = {"summary": "已完成联调", "description": _status("1. 增加重试\n2. 上线")}
    out, warning = _meta(Writer(broken, ModelError("offline")), dict(_topic(), **old))
    assert warning == "METADATA_FALLBACK:topic-1"
    assert out == old


def test_failed_corrections_discard_invalid_answers_without_blocking_publication():
    from memos.project_memory.judge import ModelRequestError

    plan = {"assignments": [{"topic": _topic(), "episodes": _episodes()}]}
    for key in ("summary", "description"):
        field = f"topic_{key}"
        first = {"summary": "导出已上线", "description": "暂无标签"}
        for retry in [{key: "终稿。未校验。" * 50}, {key: " "}, ModelRequestError("offline")]:
            out = attach_metadata(Writer(first, retry), plan, LIMITS, field=field)
            (assignment,) = out["assignments"]
            assert assignment["metadata"] == {field: "导出重试"}
            assert not assignment.get("metadata_failed")
            assert out["warnings"] == ["METADATA_FALLBACK:topic-1"]


def test_invalid_description_cannot_replace_existing_progress():
    from memos.project_memory.judge import ModelOutputError

    topic = dict(_topic(), topic_description=_status("等待联调。"))
    result, warning = topic_metadata(
        Writer({"description": _status("重试 99 次。")}, ModelOutputError("raw reply")),
        topic,
        _episodes(),
        field="topic_description",
    )
    assert result == {"topic_description": topic["topic_description"]}
    assert warning == "METADATA_FALLBACK:topic-1"


def test_description_can_be_cut_even_when_the_budget_cannot_fit_section_headers():
    limits = LengthSettings(description_base=3, description_cap=3)
    raw = {"description": _status("灰度已通过。")}
    out, warning = topic_metadata(
        Writer(raw, raw), _topic(), _episodes(), limits, field="topic_description"
    )
    assert 0 < count_units(out["topic_description"]) <= 3
    assert warning == "METADATA_TRUNCATED:topic-1"


def test_joint_refresh_recovers_valid_siblings_across_attempts_without_promoting_plans():
    good = _status("已完成联调。")
    writer = Writer(
        {"summary": "优化导出"}, {"description": good + "\n\n**后续计划**\n- 后续发布。"}
    )
    out, _ = _meta(writer)
    assert out == {"topic_summary": "优化导出", "topic_description": good}


def test_joint_refresh_does_not_accept_a_description_that_repeats_the_summary():
    repeated = {"summary": "优化导出", "description": _status("优化导出。")}
    out, warning = _meta(Writer(repeated, repeated), dict(_topic(), topic_description="旧正文。"))
    assert out == {"topic_summary": "优化导出", "topic_description": "旧正文。"}
    assert warning == "METADATA_FALLBACK:topic-1"


def test_empty_replies_publish_fallback_unless_both_requests_failed():
    from memos.project_memory.judge import ModelOutputError, ModelRequestError

    plan = {
        "assignments": [{"topic": _topic(), "episodes": _episodes(), "metadata_failed": True}],
        "warnings": [],
    }
    for answers in [
        ({}, {}),
        ({"summary": " "}, ModelOutputError("empty")),
        (ModelRequestError("offline"), {}),
        ({}, ModelRequestError("offline")),
    ]:
        out = attach_metadata(Writer(*answers), plan, field="topic_summary")
        (assignment,) = out["assignments"]
        assert not assignment.get("metadata_failed")
        assert assignment["metadata"] == {"topic_summary": "导出重试"}
    with pytest.raises(ModelRequestError):
        attach_metadata(
            Writer(ModelRequestError("offline"), ModelRequestError("offline")),
            plan,
            field="topic_summary",
        )


def test_partial_empty_joint_reply_preserves_both_new_and_existing_text():
    out, warning = _meta(
        Writer({"summary": "新目标"}, {}), dict(_topic(), topic_description="旧正文。")
    )
    assert out == {"topic_summary": "新目标", "topic_description": "旧正文。"}
    assert warning == "METADATA_FALLBACK:topic-1"


def test_new_topic_fallback_never_promotes_a_draft():
    out, _ = _meta(Writer({}, {}), dict(_topic(), deliverable="导出容错"))
    assert out == {"topic_summary": "导出容错", "topic_description": "导出容错"}


def test_corrects_status_in_summary_and_list_in_description():
    good = {"summary": "优化导出", "description": _status("发布暂停。")}
    for bad in [
        dict(good, summary="导出已上线"),
        dict(good, description=_status("决策：增加重试\n经验：使用退避")),
        dict(good, description=_status("1. 开始联调\n2. 联调结束")),
        dict(good, description=_status("优化导出")),
    ]:
        writer = Writer(bad, good)
        out, warning = _meta(writer, episodes=_episodes("发布暂停。"))
        assert (
            writer.inputs[1]["validation_error"].isascii() and writer.inputs[1]["validation_error"]
        )
        assert out["topic_description"] == good["description"] and warning is None


def test_each_assigned_topic_gets_one_independent_overview():
    episodes = _episodes("导出改为评估可行性，导入工作暂停。")
    assignments = [
        {"topic": dict(_topic(), topic_summary="开发导出"), "episodes": episodes},
        {"topic": dict(_topic(0), id="other", topic_name="导入"), "episodes": episodes},
    ]
    writer = Writer(
        {"summary": "评估导出可行性", "description": _status("范围调整为仅评估。", "未说明。")},
        {"summary": "开发导入", "description": _status("工作暂停。", "未说明。")},
    )
    result = attach_metadata(writer, {"assignments": assignments})
    assert [x["name"] for x in writer.inputs] == ["导出重试", "导入"]
    first, second = result["assignments"]
    assert first["metadata"]["topic_summary"] == "评估导出可行性"
    assert second["metadata"]["topic_description"] == _status("工作暂停。", "未说明。")


def test_corrects_verbatim_goal_and_repeated_status_in_description():
    good = {"summary": "优化导出，减少中断。", "description": _status("联调已完成。")}
    for bad in ["优化导出，减少中断。联调已完成。", "联调已完成。联调已完成。"]:
        writer = Writer(dict(good, description=_status(bad)), good)
        result, _ = _meta(writer, episodes=_episodes("联调已完成。"))
        assert result["topic_description"] == good["description"]


def test_late_episode_is_marked_and_history_is_not_current_evidence():
    topic = dict(_topic(), last_chat_time="2026-12-01", topic_description="已发布。")
    topic["decisions"][0]["history"] = [{"content": "废弃值 91"}]
    episodes = [dict(_episodes()[0], last_chat_time="2026-11-01")]
    writer = Writer(
        {"summary": "改进导出", "description": _status("当前采用 91。")},
        {"summary": "改进导出", "description": _status("已发布。")},
    )
    out, _ = _meta(writer, topic, episodes)
    assert out["topic_description"] == _status("已发布。")
    for inputs in writer.inputs:
        assert inputs["episode_summaries"] == []
        assert inputs["evidence"]["backfill"] == [episodes[0]["episode_summary"]]
        assert "No current update" in inputs["briefing"]


def test_only_refresh_stale_or_legacy_overviews_and_keep_the_old_plan_immutable():
    same = {"summary": "开发导出", "description": _status("开发中。")}
    writer = Writer(same, same, {"summary": "开发导出", "description": _status("已经暂停。")}, same)
    plan = attach_metadata(
        writer,
        {
            "assignments": [
                {"topic": dict(_topic(), id=tid), "episodes": _episodes()} for tid in ("a", "b")
            ]
        },
    )
    first, second = plan["assignments"]
    first["topic"].update(topic_description="暂停开发。", version=2)
    second["topic"].update(version=3)
    refreshed = attach_metadata(writer, plan)
    assert len(writer.inputs) == 3
    assert writer.inputs[-1]["previous_description"] == "暂停开发。"
    assert first["metadata"]["topic_description"] == _status("开发中。")
    assert refreshed["assignments"][0]["metadata"]["topic_description"] == _status("已经暂停。")
    del refreshed["assignments"][1]["metadata_basis"]
    attach_metadata(writer, refreshed)
    assert len(writer.inputs) == 4


def test_review_is_not_approval_and_assessment_is_not_implementation():
    writer = Writer(
        {"summary": "评估离线翻译的可行性", "description": _status("评估报告已评审。", "未说明。")}
    )
    result, warning = _meta(
        writer, topic={"topic_name": "离线翻译"}, episodes=_episodes("只做可行性评估，报告已评审")
    )
    assert warning is None
    assert result["topic_description"] == _status("评估报告已评审。", "未说明。")
    assert "Keep scope qualifiers" in writer.prompts[0]
    assert "“Reviewed” does not imply “approved”" in writer.prompts[0]


def test_metadata_follows_user_language_even_when_the_old_overview_uses_another():
    topic = dict(_topic(0), topic_summary="优化导出，减少中断。", topic_description="正在开发。")
    writer = Writer(
        {
            "summary": "Improve exports to avoid interruptions.",
            "description": _status("Testing is complete.", "Method unspecified."),
        }
    )
    episode = _episodes("Improve exports to avoid interruptions. Testing is complete.")
    result, warning = _meta(writer, topic, episode)
    assert warning is None
    assert "Apply this to both summary and description" in writer.prompts[0]
    assert "If the language changes" in writer.prompts[0]
    assert result["topic_summary"] == "Improve exports to avoid interruptions."
    assert result["topic_description"] == _status("Testing is complete.", "Method unspecified.")


def test_filter_other_deliverables_before_summarizing_or_reusing_prior_status():
    topic = dict(
        _topic(0),
        topic_name="账户迁移",
        topic_summary="迁移历史账户。",
        topic_description="迁移已回滚。支付网关已上线。",
    )
    writer = Writer(
        {"summary": "迁移历史账户。", "description": _status("仍运行旧系统。", "未说明。")}
    )
    _meta(writer, topic, _episodes("账户迁移仍运行旧系统。支付网关改造已发布。"))
    assert "Filter by deliverable first" in writer.prompts[0]
    assert "Remove unrelated work from the old overview" in writer.prompts[0]


def test_description_never_requests_plans_even_when_routing_drafts():
    for pending in ([], [{"kind": "timeline", "draft_id": "d", "content": "灰度完成"}]):
        writer = Writer({"summary": "改进导出", "description": _status("联调已完成。")})
        topic_metadata(writer, _topic(), _episodes(), pending=pending)
        (prompt,) = writer.prompts
        assert prompt.index("Current approach") < prompt.index("Current progress")
        assert "even in other languages" in prompt
        for key in ("approach_prefix", "progress_prefix"):
            assert f"<{key}>" in prompt
        assert "200" in prompt and "README" in prompt and "release notes" in prompt
        for text in (prompt, writer.inputs[0]["briefing"]):
            assert "Exclude plans" in text
            for old in (
                "plan_prefix",
                "Next steps",
                "optional task bullets",
                "owner and timing",
                "outstanding plans",
                "Plan is optional",
                "For each task",
                "Pat will request access",
            ):
                assert old not in text


def test_description_allows_current_values_and_discards_inline_plans():
    status = _status("灰度已完成。", "导出采用 /api/export，阈值为 2。")
    plan = "小林周一跟进权限。"
    writer = Writer({"summary": "改进导出", "description": status + "后续计划: " + plan})
    result, warning = _meta(writer, episodes=_episodes(status + plan), limits=LengthSettings())
    assert result["topic_description"] == status
    assert warning is None and len(writer.inputs) == 1


def test_invalid_plan_or_invented_parameter_gets_corrective_feedback():
    good = {"summary": "改进导出", "description": _status("灰度已完成。")}
    for bad in [
        "后续计划：等审批。",
        "已启用阈值 99。",
        "已启用阈值为99。",
        "已启用 /unknown。",
    ]:
        writer = Writer(dict(good, description=_status(bad)), good)
        result, warning = _meta(writer, episodes=_episodes("灰度已完成。"))
        assert writer.inputs[1]["validation_error"]
        assert result["topic_description"] == good["description"] and warning is None


def test_first_pass_prioritizes_the_five_latest_events_over_a_long_old_description():
    topic = dict(_topic(), topic_description="旧版排查记录。" * 100)
    topic["timeline"] = [
        {"content": event, "time": "2026-11-09", "message_seq": i}
        for i, event in enumerate(
            ["旧方案", "开始开发", "完成开发", "完成联调", "灰度通过", "发布受阻"]
        )
    ]
    writer = Writer({"summary": "改进导出", "description": _status("生产发布受阻。")})
    _meta(writer, topic, _episodes("发布受阻。"), LengthSettings(metadata_input=48))
    (inputs,) = writer.inputs
    assert inputs["evidence"]["timeline"] == [
        "发布受阻",
        "灰度通过",
        "完成联调",
        "完成开发",
        "开始开发",
    ]
    assert inputs["episode_summaries"] == ["发布受阻。"]
    assert 0 < count_units(inputs["previous_description"]) <= 24
    (prompt,) = writer.prompts
    assert "evidence.timeline" in prompt and "newest first" in prompt
    assert "one idea per sentence" in prompt
    assert "commas or semicolons" in prompt


def test_correction_keeps_the_five_event_window_unless_compressing():
    topic = dict(_topic(), timeline=[{"content": str(i)} for i in range(6)])
    writer = Writer(
        {"summary": "改进导出", "description": "缺少段落"},
        {"summary": "改进导出", "description": _status("发布受阻。")},
    )
    _meta(writer, topic)
    first, retry = writer.inputs
    assert first["evidence"]["timeline"] == retry["evidence"]["timeline"] == list("01234")
    assert "Exclude plans" in retry["validation_error"]
    assert "active plan" not in retry["validation_error"]
    assert "previous_output" not in retry


def test_soft_limit_uses_characters_and_focuses_on_three_latest_events():
    topic = _topic()
    topic["timeline"] = [
        {"content": event, "time": "2026-11-09", "message_seq": i}
        for i, event in enumerate(["开始开发", "完成开发", "完成联调", "灰度通过", "发布受阻"])
    ]
    initial = {
        "summary": "改进导出",
        "description": _status(("Export " * 29)[:199] + "x"),
    }
    assert len(initial["description"].split("- ")[-1]) == 200
    writer = Writer(initial)
    assert _meta(writer, topic, limits=LengthSettings())[1] is None
    assert len(writer.inputs) == 1

    initial["description"] += "."
    assert count_units(initial["description"]) < 800
    writer = Writer(initial, {"summary": "另一目标", "description": _status("生产发布受阻。")})
    result, warning = _meta(writer, topic, limits=LengthSettings())
    first, retry = writer.inputs
    assert len(first["evidence"]["timeline"]) == 5
    assert retry["evidence"]["timeline"] == ["发布受阻", "灰度通过", "完成联调"]
    assert retry["previous_output"] == initial
    assert list(retry)[-1] == "briefing"
    feedback = retry["validation_error"]
    assert "201 characters" in feedback and "200" in feedback and "too long" in feedback
    assert "evidence.timeline" in feedback and "blockers" in feedback
    assert result == {"topic_summary": "改进导出", "topic_description": _status("生产发布受阻。")}
    assert warning is None


def test_soft_retry_keeps_the_shorter_valid_answer_without_forcing_truncation():
    initial = {"summary": "改进导出", "description": _status("甲" * 850)}
    for answer, expected in [
        (ModelError("offline"), initial),
        (dict(initial, description=_status("乙" * 900)), initial),
        (
            dict(initial, description=_status("乙" * 820)),
            dict(initial, description=_status("乙" * 820)),
        ),
    ]:
        writer = Writer(initial, answer)
        result, warning = topic_metadata(writer, _topic(), _episodes(), entry_types=["decision"])
        assert len(writer.inputs) == 2
        assert writer.inputs[1]["evidence"]["timeline"] == []
        assert result["topic_description"] == expected["description"] and warning is None


def test_compression_preserves_first_route_scores_and_honors_hard_budget():
    draft = {"kind": "timeline", "draft_id": "d", "content": "灰度完成"}
    initial = {"summary": "改进导出", "description": _status("甲" * 1000)}
    writer = Writer(
        dict(initial, timeline_matches=[{"n": 1, "confidence": 0.95}]),
        dict(
            initial, description=_status("乙" * 950), timeline_matches=[{"n": 1, "confidence": 0.1}]
        ),
    )
    scores = {}
    result, warning = topic_metadata(writer, _topic(0), _episodes(), pending=[draft], scores=scores)
    assert len(writer.inputs) == 2
    assert scores["d"][0] == 0.95
    assert count_units(result["topic_description"]) <= 800
    assert warning == "METADATA_TRUNCATED:topic-1"


def test_long_invalid_output_gets_both_corrections_without_reusing_invalid_facts():
    invalid = {"summary": "改进导出", "description": _status("正在排查。" * 200)}
    writer = Writer(invalid, {"summary": "改进导出", "description": _status("发布受阻。")})
    result, warning = _meta(writer, limits=LengthSettings())
    retry = writer.inputs[1]
    assert "repetition" in retry["validation_error"]
    assert f"{len('正在排查。' * 200)} characters" in retry["validation_error"]
    assert "previous_output" not in retry
    assert warning is None and result["topic_description"] == _status("发布受阻。")


def test_description_example_drops_former_methods_and_expired_plans_without_leaking_placeholders():
    status = _status("The pilot is ready.", "Use streaming.")
    plan = "Pat will check access."
    writer = Writer(
        {"summary": "Improve exports", "description": status + "\n\n<plan_prefix>" + plan}
    )
    out, warning = _meta(writer, episodes=_episodes(status + plan), limits=LengthSettings())
    assert out["topic_description"] == status and warning is None
    assert "including the fact of its cancellation" in writer.prompts[0]
    assert "Only the pilot is ready." in writer.prompts[0]


def test_missing_reversed_empty_or_duplicate_sections_are_rewritten():
    status = _status("灰度已完成。", "按退避重试。")
    good = {"summary": "改进导出", "description": status}
    for invalid in [
        "按退避重试。灰度已完成。",
        "当前进展：灰度已完成。",
        "当前做法：按退避重试。",
        "当前进展：灰度已完成。\n\n当前做法：按退避重试。",
        "当前做法：\n\n当前进展：灰度已完成。",
        "当前做法：按退避重试。\n\n当前进展：\n\n**后续计划**\n- 周一发布。",
        status + "\n\n当前进展：准备发布。",
    ]:
        writer = Writer(dict(good, description=invalid), good)
        result, warning = _meta(writer)
        assert result["topic_description"] == status and warning is None
        assert writer.inputs[1]["validation_error"].isascii()


def test_hard_limit_keeps_current_progress_and_discards_plans():
    initial = {
        "summary": "改进导出",
        "description": "当前做法："
        + "甲" * 65
        + "\n\n当前进展：发布受阻。\n\n**后续计划**\n- 小林周一跟进。",
    }
    out, warning = _meta(Writer(initial, ModelError("offline")))
    status = out["topic_description"]
    assert status.startswith("**Current approach**")
    assert status.endswith("\n\n**Latest progress**\n- 发布受阻。")
    assert count_units(status) <= 35 and warning == "METADATA_TRUNCATED:topic-1"


def test_invalid_compression_retains_the_validated_description():
    status = _status("甲" * 820)
    initial = {"summary": "改进导出", "description": status}
    writer = Writer(initial, dict(initial, description="灰度已完成。"))
    out, warning = _meta(writer, limits=LengthSettings())
    assert len(writer.inputs) == 2
    assert out["topic_description"] == status and warning is None


def test_briefing_reminder_follows_long_inputs_with_or_without_route_scoring():
    for pending in ([], [{"kind": "timeline", "draft_id": "draft", "content": "灰度完成"}]):
        writer = Writer({"summary": "改进导出", "description": _status("灰度完成。")})
        topic_metadata(writer, _topic(), _episodes(), pending=pending)
        assert writer.prompts[0].endswith("[user]\n{inputs}")
        (inputs,) = writer.inputs
        assert list(inputs).index("evidence") < list(inputs).index("briefing")
        reminder = inputs["briefing"]
        assert "evidence.timeline" in reminder
        assert "200 characters" in reminder and "100 Chinese" not in reminder


def test_incoming_progress_precedes_historical_timeline_on_both_attempts():
    topic = dict(
        _topic(),
        last_chat_time="2026-11-10",
        topic_description="灰度仍在等待审批。" * 30,
        timeline=[{"content": "审批未完成", "message_seq": i} for i in range(5)],
    )
    episodes = [
        {"episode_summary": "审批通过。", "last_chat_time": "2026-11-11"},
        {"episode_summary": "生产已上线。", "last_chat_time": "2026-11-12"},
    ]
    writer = Writer(
        {"summary": "改进导出", "description": _status("甲" * 810)},
        {"summary": "改进导出", "description": _status("生产已上线。")},
    )
    out, warning = _meta(writer, topic, episodes, LengthSettings(metadata_input=44))
    assert warning is None and out["topic_description"] == _status("生产已上线。")
    first, retry = writer.inputs
    for inputs, size in [(first, 5), (retry, 3)]:
        assert inputs["episode_summaries"] == ["审批通过。", "[latest] 生产已上线。"]
        assert inputs["evidence"]["timeline"] == ["审批未完成"] * size
        assert "episode_summaries" in inputs["briefing"]
    assert "historical reference" in writer.prompts[0]
    assert "episode_summaries" in retry["validation_error"]


def test_readme_keeps_distinct_release_notes_and_blockers_without_a_style_retry():
    description = (
        _status(
            "预发支持断点续传。\n- 修复重连时重复写入。\n- 生产等待授权。",
            "按游标分批读取。每批直接写入文件。",
        )
        + "\n\n**后续计划**\n- 小齐周一申请权限。\n- 小周获批后灰度。"
    )
    writer = Writer({"summary": "优化导出", "description": description})
    out, warning = _meta(writer, limits=LengthSettings())
    assert out["topic_description"] == description.split("**后续计划**")[0].rstrip()
    assert warning is None and len(writer.inputs) == 1
    assert (
        _meta(Writer({}, ModelError("offline")), dict(_topic(), **out), limits=LengthSettings())[0]
        == out
    )


def test_only_oversized_section_is_edited_even_if_the_rewrite_changes_other_sections():
    for i, name in enumerate(("approach", "progress")):
        bodies = ["按游标读取。", "已支持续传。"]
        bodies[i] = "甲" * 201

        def status(parts):
            return _status(parts[1], parts[0])

        initial = {"summary": "优化导出", "description": status(bodies)}
        writer = Writer(initial, dict(initial, description=status(["改动", "上线"])))
        out, warning = _meta(writer, limits=LengthSettings())
        assert name in writer.inputs[1]["validation_error"]
        bodies[i] = ["改动", "上线"][i]
        assert out["topic_description"] == status(bodies) and warning is None

        writer = Writer(initial, ModelError("offline"))
        out, warning = _meta(writer, limits=LengthSettings())
        assert out["topic_description"] == initial["description"] and warning is None


def test_compression_cannot_restore_or_add_a_plan():
    plan = "\n\n**后续计划**\n- 小齐周一跟进审批。"
    for old, new in [(plan, ""), ("", plan)]:
        original = _status("甲" * 201) + old
        writer = Writer(
            {"summary": "优化导出", "description": original},
            {"summary": "优化导出", "description": _status("待审批。") + new},
        )
        out, warning = _meta(writer, limits=LengthSettings())
        assert out["topic_description"] == _status("待审批。") and warning is None
        assert "Exclude plans" in writer.inputs[1]["validation_error"]
        assert "后续计划" not in writer.inputs[1]["previous_output"]["description"]


def test_bullets_still_require_distinct_grounded_content():
    good = {"summary": "优化导出", "description": _status("预发支持续传。")}
    for bad in [
        "- ",
        "- 预发支持续传。",
        "- 未验证 99 行。",
        "- 优化导出。",
        "### 其他",
        "另一个段落",
    ]:
        writer = Writer(dict(good, description=good["description"] + "\n" + bad), good)
        out, warning = _meta(writer, limits=LengthSettings())
        assert len(writer.inputs) == 2
        assert out["topic_description"] == good["description"] and warning is None


def test_short_sentences_and_formatted_numbers_do_not_trigger_a_style_retry():
    progress = "Export v1.2 handles 1,000,000,000 rows. Production is paused."
    writer = Writer({"summary": "Improve exports", "description": _status(progress)})
    _meta(writer, episodes=_episodes(progress), limits=LengthSettings())
    assert len(writer.inputs) == 1


def test_markers_render_a_readme_without_leaking_into_the_saved_description():
    writer = Writer(
        {
            "summary": "优化导出",
            "description": (
                "<approach_prefix>\n按游标读取。\n\n<progress_prefix>\n- 已支持续传。\n- 等待授权。"
                "\n\n<plan_prefix>\n- 小齐周一申请权限。\n- 小周获批后灰度。"
            ),
        }
    )
    result, warning = _meta(writer, limits=LengthSettings())
    assert warning is None
    assert result["topic_description"] == (
        "**Current approach**\n按游标读取。\n\n**Latest progress**\n- 已支持续传。\n- 等待授权。"
    )


def test_soft_edit_counts_the_whole_progress_list_and_preserves_separate_results():
    base = _status("")
    initial = {"summary": "优化导出", "description": base + "甲" * 110 + "\n- " + "乙" * 110}
    for results, expected in [
        ("已获权限。", initial["description"]),
        ("已获权限。\n- 灰度通过。", base + "已获权限。\n- 灰度通过。"),
    ]:
        writer = Writer(initial, dict(initial, description=base + results))
        out, warning = _meta(writer, limits=LengthSettings())
        assert "progress is too long" in writer.inputs[1]["validation_error"]
        assert out["topic_description"] == expected and warning is None


def test_legacy_cached_reply_cannot_restore_a_plan_or_change_the_validation_basis():
    from memos.project_memory.add_merge import metadata_basis, prepare_merge
    from tests.project_memory.test_add_merge import plan_for

    plan = plan_for({"kind": "timeline", "content": "灰度通过。"})
    assignment = plan["assignments"][0]
    old = _status("等待审批。") + "\n\n**后续计划**\n- 等待审批后灰度。"
    assignment["topic"]["topic_description"] = old
    assignment["metadata_basis"] = metadata_basis(assignment["topic"])
    assignment["metadata"] = {
        "topic_description": _status("灰度通过。") + "\n\n**后续计划**\n- 周一发布。",
    }
    (edit,) = prepare_merge(Writer(), plan)["topics"]
    assert edit["topic"]["topic_description"] == _status("灰度通过。")
    assert edit["metadata_basis"]["topic_description"] == old
    assert assignment["metadata"]["topic_description"].endswith("周一发布。")


def test_summary_requests_only_stable_goal_and_scores_candidates():
    pending = [{"kind": "timeline", "draft_id": "d", "content": "灰度完成。"}]
    scores = {}
    writer = Writer(
        {
            "summary": "改进导出",
            "description": ["invalid sibling"],
            "timeline_matches": [{"n": 1, "confidence": 0.96}],
        }
    )
    result, warning = topic_metadata(
        writer, _topic(), _episodes(), field="topic_summary", pending=pending, scores=scores
    )
    assert result == {"topic_summary": "改进导出"} and warning is None
    assert scores == {"d": (0.96, "")}
    (prompt,) = writer.prompts
    assert "## summary" in prompt and "## description" not in prompt
    assert '"description"' not in prompt and "timeline_matches" in prompt
    assert writer.inputs[0]["field"] == "topic_summary"
    assert "progress_prefix" not in prompt and "README" not in writer.inputs[0]["briefing"]


def test_description_never_scores_or_validates_a_sibling_summary():
    status = _status("等待授权。")
    pending = [{"kind": "timeline", "draft_id": "d", "content": "等待授权。"}]
    scores = {}
    writer = Writer(
        {"summary": 99, "description": status, "timeline_matches": [{"n": 1, "confidence": 1}]}
    )
    result, warning = topic_metadata(
        writer, _topic(), _episodes(), field="topic_description", pending=pending, scores=scores
    )
    assert result == {"topic_description": status} and warning is None
    assert not scores
    (prompt,) = writer.prompts
    assert "## description" in prompt and "## summary" not in prompt
    assert '"summary"' not in prompt and "timeline_matches" not in prompt
    assert "Exclude plans" in prompt and "Exclude plans" in writer.inputs[0]["briefing"]
    assert writer.inputs[0]["field"] == "topic_description"
    assert "pending_timeline" not in writer.inputs[0]


def test_independent_overview_retry_compression_and_fallback():
    topic = dict(_topic(), topic_summary="改进导出", topic_description=_status("等待授权。"))
    for key, long in (("summary", "甲" * 15), ("description", _status("甲" * 220))):
        field = f"topic_{key}"
        writer = Writer({key: long}, {key: topic[field]})
        result, warning = topic_metadata(writer, topic, _episodes(), LIMITS, field=field)
        assert not warning and result == {field: topic[field]}
        first, second = writer.inputs
        assert first["field"] == second["field"] == field
        assert second["previous_output"] == {key: long}
        assert second["previous_length"] == {key: count_units(long)}
        writer = Writer({"other": "should be ignored"}, ModelError("down"))
        result, warning = topic_metadata(writer, topic, _episodes(), field=field)
        assert warning == "METADATA_FALLBACK:topic-1" and result == {field: topic[field]}
        assert key in writer.inputs[1]["validation_error"]


def test_partial_overview_merges_preserve_the_other_field_and_ignore_a_joint_checkpoint():
    from memos.project_memory.add_merge import metadata_basis, prepare_merge
    from tests.project_memory.test_add_merge import plan_for

    plan = plan_for({"kind": "timeline", "content": "灰度通过。"})
    assignment = plan["assignments"][0]
    old = {"topic_summary": "导出", "topic_description": _status("等待授权。")}
    assignment["topic"].update(old)
    assignment["metadata_basis"] = metadata_basis(assignment["topic"])
    assignment["metadata"] = old.copy()
    for key, value in [("summary", "改进导出"), ("description", _status("灰度通过。"))]:
        field = f"topic_{key}"
        writer = Writer({key: value})
        out = attach_metadata(writer, plan, field=field)
        assert out["assignments"][0]["metadata"] == {field: value}
        (edit,) = prepare_merge(writer, out)["topics"]
        assert {k: edit["topic"][k] for k in old} == {**old, field: value}
        assert assignment["metadata"] == old


def test_description_example_puts_both_sections_in_one_json_string():
    import json

    from memos.project_memory.judge import split_prompt

    writer = Writer({"description": _status("已通过。")})
    topic_metadata(writer, _topic(), _episodes(), field="topic_description")
    system, _ = split_prompt(writer.prompts[0])
    example = json.loads(system.splitlines()[-1])
    assert set(example) == {"description"}
    content = example["description"]
    assert content.startswith("<approach_prefix>\n")
    assert "\n\n<progress_prefix>\n- " in content
    assert "<plan_prefix>" not in content
    assert "JSON object" in writer.inputs[0]["briefing"]


def test_legacy_headings_are_read_but_new_sections_use_english_labels():
    from memos.project_memory.add_merge import _description_parts, _render_description

    for progress in ("当前进展", "最新进展"):
        legacy = f"**当前做法**\n按批导出。\n\n**{progress}**\n- 导出验证通过。"
        parts = _description_parts(legacy)
        assert parts == ["按批导出。", "导出验证通过。"]
        assert _render_description(parts) == _status("导出验证通过。", "按批导出。")
        assert _description_parts(_render_description(parts)) == parts


@pytest.mark.parametrize("key", ["summary", "description"])
def test_invalid_json_overview_is_never_published_logged_or_used_for_routing(caplog, key):
    from unittest.mock import Mock

    from memos.project_memory.entry_budget import guarded
    from memos.project_memory.judge import ModelHub

    retry = "private-overview " * 50
    field = "topic_" + key
    llm = Mock()
    llm.generate.side_effect = ["first answer", retry]
    scores = {}
    pending = [{"kind": "timeline", "draft_id": "d", "content": "灰度完成。"}]
    with caplog.at_level("INFO"):
        out, warning = guarded(
            lambda: topic_metadata(
                ModelHub(llm, jev={}),
                _topic(),
                _episodes(),
                LIMITS,
                field=field,
                scores=scores,
                pending=pending,
            ),
            lambda: None,
            5,
        )
    assert llm.generate.call_count == 2
    assert out == {field: "导出重试"} and not scores
    assert warning == "METADATA_FALLBACK:topic-1"
    assert "private-overview" not in caplog.text


def test_plain_text_retry_requests_json_without_echoing_the_invalid_reply():
    from memos.project_memory.judge import ModelOutputError

    writer = Writer(ModelOutputError("private text"), {"summary": "优化导出"})
    result, warning = topic_metadata(writer, _topic(), _episodes(), field="topic_summary")
    assert result == {"topic_summary": "优化导出"} and warning is None
    assert "JSON" in writer.inputs[1]["validation_error"]
    assert "private text" not in str(writer.inputs[1])


def test_raw_output_is_discarded_even_when_the_provider_then_fails():
    from unittest.mock import Mock

    from memos.project_memory.judge import ModelHub

    llm = Mock()
    llm.generate.side_effect = ["Plain overview", TimeoutError(), TimeoutError()]
    out, warning = topic_metadata(
        ModelHub(llm, jev={}), _topic(), _episodes(), field="topic_summary"
    )
    assert out == {"topic_summary": "导出重试"}
    assert warning == "METADATA_FALLBACK:topic-1"


def test_invalid_compression_cannot_introduce_unsupported_numbers():
    initial = {"summary": "改进导出", "description": _status("甲" * 850)}
    text = _status("阈值 99")
    result, warning = _meta(
        Writer(initial, dict(initial, description=text)), limits=LengthSettings()
    )
    assert result["topic_description"] == initial["description"]
    assert warning is None


def test_raw_compression_reply_preserves_the_validated_text_within_budget():
    from memos.project_memory.judge import ModelOutputError

    writer = Writer({"description": _status("灰度已通过。", "甲" * 65)}, ModelOutputError("raw"))
    result, warning = topic_metadata(
        writer, _topic(), _episodes(), LIMITS, field="topic_description"
    )
    text = result["topic_description"]
    assert text.startswith("**Current approach**") and text.endswith("- 灰度已通过。")
    assert count_units(text) <= 35
    assert warning == "METADATA_TRUNCATED:topic-1"


def test_invalid_refresh_cannot_overwrite_an_existing_topic_summary():
    from memos.project_memory.judge import ModelOutputError

    topic = dict(_topic(), topic_summary="改进导出，避免中断。")
    for bad in [
        {"summary": "1. 重试\n2. 上线"},
        {"summary": "导出 9999 份"},
        {"summary": "已完成开发"},
        ModelOutputError("invalid raw output"),
    ]:
        result, warning = topic_metadata(
            Writer(bad, bad), topic, _episodes(), field="topic_summary"
        )
        assert result == {"topic_summary": topic["topic_summary"]}
        assert warning == "METADATA_FALLBACK:topic-1"


def test_scope_change_is_in_the_single_field_prompt_and_good_retry_replaces_history():
    old = "评估导出功能可行性。"
    new = "为财务团队开发批量发票导出功能。"
    writer = Writer({"summary": "已完成评估"}, {"summary": new})
    result, warning = topic_metadata(
        writer,
        dict(_topic(), topic_summary=old),
        _episodes("已确认从可行性评估转为开发面向财务的批量发票导出。"),
        field="topic_summary",
    )
    assert result == {"topic_summary": new} and not warning
    for prompt, inputs in zip(writer.prompts, writer.inputs, strict=True):
        assert "changed scope" in inputs["briefing"]
        assert "previous_summary" in prompt and "assessment" in prompt
        assert "Do not copy" in prompt
        assert inputs["previous_summary"] == old


@pytest.mark.parametrize("reply", ["", "private-overview"])
def test_overview_parse_failure_leaves_one_correction_budget_and_no_raw_payload(reply):
    from unittest.mock import Mock

    from memos.project_memory.judge import ModelHub, ModelOutputError

    llm = Mock()
    llm.generate.return_value = reply
    with pytest.raises(ModelOutputError) as failure:
        ModelHub(llm, jev={}).write("episode.metadata", "[user]\n{inputs}", {})
    assert llm.generate.call_count == 1
    assert "private-overview" not in str(failure.value)
    assert "private-overview" not in repr(vars(failure.value))
