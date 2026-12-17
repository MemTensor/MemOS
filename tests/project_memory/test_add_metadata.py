from memos.project_memory.add_limits import LengthSettings, count_units
from memos.project_memory.add_merge import attach_metadata, topic_metadata
from memos.project_memory.judge import ModelError
from memos.project_memory.merge_decision import _revision_text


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


def _meta(writer, topic=None, episodes=None, limits=LIMITS):
    return topic_metadata(writer, topic or _topic(), episodes or _episodes(), limits)


def test_prompt_states_the_budget_that_grows_with_the_topic_and_the_drafts():
    writer = Writer({"summary": "导出重试", "description": "导出失败重试 2 次。"})
    metadata, warning = _meta(
        writer, episodes=_episodes(drafts=[("decision", "重试上限改为 5 次")])
    )
    assert "不超过 10 字" in writer.prompts[0] and "不超过 40 字" in writer.prompts[0]
    assert metadata["topic_description"] == "导出失败重试 2 次。" and warning is None


def test_an_overlong_answer_is_sent_back_to_be_compressed():
    long = "导出功能已完成开发。联调时发现部分请求无法正常返回，目前仍在排查原因，暂停对外发布。"
    writer = Writer(
        {"summary": "导出重试", "description": long},
        {"summary": "导出重试", "description": "导出失败重试 2 次。"},
    )
    metadata, warning = _meta(writer)
    assert writer.inputs[1]["previous_output"]["description"] == long
    assert writer.inputs[1]["previous_length"]["description"] == count_units(long)
    assert metadata["topic_description"] == "导出失败重试 2 次。" and warning is None


def test_a_still_overlong_answer_is_cut_at_a_sentence_with_a_warning():
    long = {
        "summary": "导出重试",
        "description": "导出功能已完成开发。联调时发现部分请求无法正常返回，目前仍在排查原因，暂停对外发布。",
    }
    metadata, warning = _meta(Writer(long, ModelError("down")))
    description = metadata["topic_description"]
    assert description.endswith("。") and count_units(description) <= 35
    assert warning == "METADATA_TRUNCATED:topic-1"


def test_nothing_usable_falls_back_to_the_name_with_a_warning():
    invented = {"summary": "导出重试", "description": "重试 99 次"}
    metadata, warning = _meta(Writer(invented, invented))
    assert "99" not in metadata["topic_description"] and metadata["topic_summary"]
    assert warning == "METADATA_FALLBACK:topic-1"


def test_future_wording_is_left_to_the_model_not_a_keyword_rule():
    writer = Writer({"summary": "导出重试", "description": "下一步上线导出重试。"})
    metadata, _ = _meta(writer)
    assert metadata["topic_description"] == "下一步上线导出重试。"


def test_revision_record_fits_the_timeline_limit_and_keeps_both_sides():
    old, new = "旧" * 80, "新" * 80
    text = _revision_text("张三", old, new, limit=40)
    assert count_units(text) <= 40
    assert text.startswith("张三 将结论从「旧") and "改为「新" in text
    assert _revision_text("张三", "8", "16") == "张三 将结论从「8」改为「16」"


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
    writer = Writer({"summary": "ledger 月报", "description": "月报金额从 amount 列读取。"})
    _meta(writer, _contested_topic(), _episodes())
    facts = writer.inputs[0]["evidence"]["decisions"]
    assert facts[:2] == ["月报金额改为从 amount 列读取", "月报按 UTC 统计"]
    assert not any("journal 正文" in fact for fact in facts)
    assert "尚未定论" not in writer.prompts[0]


def test_the_episode_summary_and_drafts_reach_the_prompt_separately():
    writer = Writer({"summary": "导出重试", "description": "导出失败后按退避重试。"})
    _meta(
        writer,
        episodes=_episodes(drafts=[("timeline", "重试上限 5 次"), ("decision", "按 2 的幂退避")]),
    )
    inputs = writer.inputs[0]
    assert inputs["episode_summaries"] == ["导出失败后按退避重试"]
    assert inputs["evidence"]["drafts"] == ["重试上限 5 次", "按 2 的幂退避"]
    assert "已上线导出重试" in inputs["evidence"]["timeline"]
    assert "草稿不能单独证明方案已采纳" in writer.prompts[0]


def test_attach_metadata_writes_into_the_plan_and_collects_warnings():
    topic = _topic()
    plan = {"assignments": [{"topic": topic, "episodes": _episodes()}], "warnings": []}
    writer = Writer({"summary": "导出重试", "description": "导出失败后按退避重试。"})
    out = attach_metadata(writer, plan)
    assert out["assignments"][0]["metadata"] == {
        "topic_summary": "导出重试",
        "topic_description": "导出失败后按退避重试。",
    }
    assert out["warnings"] == []
    writer = Writer(ModelError("down"), ModelError("down"))
    fallback = attach_metadata(writer, plan)
    assert fallback["warnings"] == ["METADATA_FALLBACK:topic-1"]
    assert fallback["assignments"][0]["metadata"] == {
        "topic_summary": "导出重试",
        "topic_description": "",
    }


def test_metadata_prompt_separates_goal_and_status_without_assuming_record_order():
    writer = Writer({"summary": "设置重试策略", "description": "本次要求撤销固定间隔。"})
    _meta(writer, episodes=_episodes("撤销固定间隔，改用退避"))
    (prompt,) = writer.prompts
    assert "可跨版本沿用的工作目标" in prompt
    assert "列表位置不能证明哪条生效" in prompt
    assert "明确撤销" in prompt and "不代表已经部署" in prompt
    assert "只压缩超限字段" in prompt
    assert "80 字" not in prompt and "400 字" not in prompt
    assert "不超过 10 字" in prompt and "不超过 35 字" in prompt


def test_overview_orders_episodes_and_separates_history_from_status():
    topic = _topic()
    topic.update(topic_summary="改进导出，减少中断。", topic_description="等待联调。")
    topic["decisions"][0]["history"] = [{"content": "旧策略已废弃"}]
    ep = _episodes("联调完成。", [("decision", "尝试缓存")])[0]
    ep["last_chat_time"] = "2026-11-12"
    earlier = dict(ep, id="earlier", last_chat_time="2026-11-11", episode_summary="开始联调。")
    writer = Writer({"summary": topic["topic_summary"], "description": "联调完成。"})
    out, warning = _meta(writer, topic, [ep, earlier])
    assert warning is None and out["topic_description"] == "联调完成。"
    assert out["topic_summary"] == topic["topic_summary"]
    (inputs,) = writer.inputs
    assert inputs["previous_description"] == "等待联调。"
    assert inputs["previous_summary"] == topic["topic_summary"]
    assert inputs["episode_summaries"] == ["开始联调。", "联调完成。"]
    assert inputs["evidence"]["history"] == ["旧策略已废弃"]
    assert "旧策略已废弃" not in inputs["evidence"]["decisions"]


def test_tiny_budget_prioritizes_latest_episode_over_details():
    topic = dict(_topic(), topic_description="早期进展" * 50)
    episodes = [{"episode_summary": "旧" * 100}, {"episode_summary": "已经暂停。"}]
    writer = Writer({"summary": "优化导出", "description": "已经暂停。"})
    _meta(writer, topic, episodes, LengthSettings(metadata_input=8))
    assert "已经暂停。" in writer.inputs[0]["episode_summaries"]


def test_failed_refresh_keeps_old_overview_without_appending_facts():
    old = {"topic_summary": "优化导出，减少中断", "topic_description": "等待联调。"}
    broken = {"summary": "已完成联调", "description": "1. 增加重试\n2. 上线"}
    out, warning = _meta(Writer(broken, ModelError("offline")), dict(_topic(), **old))
    assert warning == "METADATA_FALLBACK:topic-1" and out == old


def test_new_topic_fallback_never_promotes_a_draft():
    out, _ = _meta(Writer({}, {}), dict(_topic(), deliverable="导出容错"))
    assert out == {"topic_summary": "导出容错", "topic_description": ""}


def test_corrects_status_in_summary_and_list_in_description():
    good = {"summary": "优化导出", "description": "发布计划已取消。"}
    for bad in [
        dict(good, summary="导出已上线"),
        dict(good, description="决策：增加重试\n经验：使用退避"),
        dict(good, description="1. 开始联调\n2. 联调结束"),
        dict(good, description="优化导出"),
    ]:
        writer = Writer(bad, good)
        out, warning = _meta(writer, episodes=_episodes("发布计划已取消。"))
        assert writer.inputs[1]["validation_error"]
        assert out["topic_description"] == good["description"] and warning is None


def test_each_assigned_topic_gets_one_independent_overview():
    episodes = _episodes("导出改为评估可行性，导入工作暂停。")
    assignments = [
        {"topic": dict(_topic(), topic_summary="开发导出"), "episodes": episodes},
        {"topic": dict(_topic(0), id="other", topic_name="导入"), "episodes": episodes},
    ]
    writer = Writer(
        {"summary": "评估导出可行性", "description": "范围调整为仅评估。"},
        {"summary": "开发导入", "description": "工作暂停。"},
    )
    result = attach_metadata(writer, {"assignments": assignments})
    assert [x["name"] for x in writer.inputs] == ["导出重试", "导入"]
    first, second = result["assignments"]
    assert first["metadata"]["topic_summary"] == "评估导出可行性"
    assert second["metadata"]["topic_description"] == "工作暂停。"


def test_corrects_verbatim_goal_and_repeated_status_in_description():
    good = {"summary": "优化导出，减少中断。", "description": "联调已完成。"}
    for bad in ["优化导出，减少中断。联调已完成。", "联调已完成。联调已完成。"]:
        writer = Writer(dict(good, description=bad), good)
        result, _ = _meta(writer, episodes=_episodes("联调已完成。"))
        assert result["topic_description"] == good["description"]


def test_late_episode_is_marked_and_history_is_not_current_evidence():
    topic = dict(_topic(), last_chat_time="2026-12-01", topic_description="已发布。")
    topic["decisions"][0]["history"] = [{"content": "废弃值 91"}]
    episodes = [dict(_episodes()[0], last_chat_time="2026-11-01")]
    writer = Writer(
        {"summary": "改进导出", "description": "当前采用 91。"},
        {"summary": "改进导出", "description": "已发布。"},
    )
    out, _ = _meta(writer, topic, episodes)
    assert out["topic_description"] == "已发布。"
    assert writer.inputs[0]["episode_summaries"][0].startswith("[earlier]")


def test_only_refresh_stale_or_legacy_overviews_and_keep_the_old_plan_immutable():
    same = {"summary": "开发导出", "description": "开发中。"}
    writer = Writer(same, same, {"summary": "开发导出", "description": "已经暂停。"}, same)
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
    assert first["metadata"]["topic_description"] == "开发中。"
    assert refreshed["assignments"][0]["metadata"]["topic_description"] == "已经暂停。"
    del refreshed["assignments"][1]["metadata_basis"]
    attach_metadata(writer, refreshed)
    assert len(writer.inputs) == 4


def test_review_is_not_approval_and_assessment_is_not_implementation():
    writer = Writer({"summary": "评估离线翻译的可行性", "description": "评估报告已评审。"})
    result, warning = _meta(
        writer, topic={"topic_name": "离线翻译"}, episodes=_episodes("只做可行性评估，报告已评审")
    )
    assert warning is None
    assert result["topic_description"] == "评估报告已评审。"
    assert "保留限定交付范围的词" in writer.prompts[0]
    assert "“已评审”仅表示做过评审，不能写成“已通过”" in writer.prompts[0]


def test_metadata_follows_user_language_even_when_the_old_overview_uses_another():
    topic = dict(_topic(0), topic_summary="优化导出，减少中断。", topic_description="正在开发。")
    writer = Writer(
        {
            "summary": "Improve exports to avoid interruptions.",
            "description": "Testing is complete.",
        }
    )
    episode = _episodes("Improve exports to avoid interruptions. Testing is complete.")
    result, warning = _meta(writer, topic, episode)
    assert warning is None
    assert "summary 和 description 都必须遵循用户输入的语种" in writer.prompts[0]
    assert "语种变化时" in writer.prompts[0]
    assert result["topic_summary"] == "Improve exports to avoid interruptions."
    assert result["topic_description"] == "Testing is complete."


def test_filter_other_deliverables_before_summarizing_or_reusing_prior_status():
    topic = dict(
        _topic(0),
        topic_name="账户迁移",
        topic_summary="迁移历史账户。",
        topic_description="迁移已回滚。支付网关已上线。",
    )
    writer = Writer({"summary": "迁移历史账户。", "description": "仍运行旧系统。"})
    _meta(writer, topic, _episodes("账户迁移仍运行旧系统。支付网关改造已发布。"))
    assert "先按交付对象筛选" in writer.prompts[0]
    assert "旧概览中的无关工作也必须删除" in writer.prompts[0]
