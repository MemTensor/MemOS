from memos.project_memory.add_limits import LengthSettings, count_units
from memos.project_memory.add_merge import _revision_text, attach_metadata, topic_metadata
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
    long = "导出失败重试 2 次。" * 8
    writer = Writer(
        {"summary": "导出重试", "description": long},
        {"summary": "导出重试", "description": "导出失败重试 2 次。"},
    )
    metadata, warning = _meta(writer)
    assert writer.inputs[1]["previous_output"]["description"] == long
    assert writer.inputs[1]["previous_length"]["description"] == count_units(long)
    assert metadata["topic_description"] == "导出失败重试 2 次。" and warning is None


def test_a_still_overlong_answer_is_cut_at_a_sentence_with_a_warning():
    long = {"summary": "导出重试", "description": "导出失败重试 2 次。" * 8}
    metadata, warning = _meta(Writer(long, ModelError("down")))
    description = metadata["topic_description"]
    assert description.endswith("。") and count_units(description) <= 35
    assert warning == "METADATA_TRUNCATED:topic-1"


def test_nothing_usable_falls_back_to_the_facts_with_a_warning():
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


def test_a_contested_decision_is_stated_as_undecided_with_every_side():
    answer = {
        "summary": "ledger 月报",
        "description": "金额来源尚未定论：林工主张读 amount 列，周工主张从 journal 正文提取。",
    }
    writer = Writer(answer)
    metadata, warning = _meta(writer, _contested_topic(), _episodes())
    facts = writer.inputs[0]["current_facts"]
    assert facts[0] == (
        "尚未定论：当前结论「月报金额改为从 amount 列读取」（林工）；"
        "另有周工主张「月报金额继续从 journal 正文提取」"
    )
    assert facts[1] == "月报按 UTC 统计"
    assert metadata["topic_description"] == answer["description"] and warning is None


def test_prompt_requires_undecided_decisions_to_list_each_side():
    writer = Writer({"summary": "导出重试", "description": "导出失败重试 2 次。"})
    _meta(writer)
    assert "尚未定论" in writer.prompts[0]
    assert "不能只写其中一方" in writer.prompts[0]


def test_the_episode_summary_and_drafts_reach_the_prompt_separately():
    writer = Writer({"summary": "导出重试", "description": "导出失败后按退避重试。"})
    _meta(
        writer,
        episodes=_episodes(drafts=[("timeline", "重试上限 5 次"), ("decision", "按 2 的幂退避")]),
    )
    inputs = writer.inputs[0]
    assert inputs["new_facts"] == ["导出失败后按退避重试", "重试上限 5 次", "按 2 的幂退避"]
    assert "已上线导出重试" in inputs["current_facts"]
    assert "不据此改写 current_facts 里决策的结论" in writer.prompts[0]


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
    assert fallback["assignments"][0]["metadata"]["topic_summary"] == "导出失败重试 2 次"
