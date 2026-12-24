"""A project identifier can name the subject without being part of the quoted result."""

import pytest

from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.extract import timeline
from memos.project_memory.extract.common import _verify_drafts
from tests.project_memory.test_add_extraction import Writer, row


def extract(messages, quote, content, kind="timeline"):
    item = {"kind": kind, "message_id": "result", "quote": quote, "content": content}
    if kind == "experience":
        messages = [
            *messages[:-1],
            row("feedback", "user", "导出超时，请改为分批回放。"),
            row("action", "assistant", "已改为分批回放。"),
            messages[-1],
        ]
        item["admission_basis"] = (
            "type:feedback｜feedback_id:feedback｜action_id:action｜success_id:result｜reason:成员确认"
        )
        item["card"] = {
            "task": "导出",
            "problem": "导出超时",
            "apply_steps": "分批回放",
            "validation": quote,
            "signal": "user",
            "status": "verified",
        }
    writer = Writer({"episode_summary": "导出项目进展", "drafts": [item]})
    return extract_episode(writer, {"id": "ep"}, messages, entry_types=[kind])


@pytest.mark.parametrize(
    ("kind", "quote", "content"),
    [
        ("timeline", "本项目的导出功能已上线。", "HX731 的导出功能已上线。"),
        ("decision", "本项目的目标是支持离线导出。", "HX731 的目标是支持离线导出。"),
        ("experience", "本项目分批回放后消除了超时。", "HX731 分批回放后消除了超时。"),
    ],
)
@pytest.mark.parametrize("separate", [True, False])
def test_project_named_in_background_preserves_content_and_exact_quote(
    kind, quote, content, separate
):
    intro = "今天讨论的是海星项目（HX731）。"
    messages = [row("result", "user", intro + quote)]
    if separate:
        messages = [
            row("intro", "user", intro, turn_id="intro"),
            row("result", "user", quote),
        ]
    result = extract(messages, quote, content, kind)
    (draft,) = result["drafts"]
    assert draft["content"] == content
    assert draft["quote"] == quote
    (ref,) = draft["source_refs"]
    assert ref["message_id"] == "result"
    assert messages[-1]["content"][ref["start"] : ref["end"]] == quote
    assert draft["authorizing_evidence_refs"] == [ref]
    assert not draft.get("supporting_sources")
    assert not result["draft_notes"]


def test_member_project_names_agent_result_without_copying_the_background():
    quote = "已完成导出，回放 200 笔全部通过。"
    messages = [row("intro", "user", "请验证 HX731。"), row("result", "assistant", quote)]
    content = "HX731 已完成导出，回放 200 笔全部通过。"
    (draft,) = extract(messages, quote, content)["drafts"]
    assert draft["content"] == content
    assert draft["authorizing_evidence_refs"] == []


@pytest.mark.parametrize(
    "background",
    [
        "项目 HX7310。",
        "项目 HX731_B。",
        "项目 HX731 与 ZT842。",
        "项目 ZT842。",
        "文档路径 docs/HX731。",
    ],
)
def test_unseen_partial_or_ambiguous_identifier_cannot_supply_scope(background):
    quote = "本项目已上线。"
    messages = [row("result", "user", background + quote)]
    assert not extract(messages, quote, "HX731 已上线。")["drafts"]


@pytest.mark.parametrize("case", ["agent", "tool", "other_session", "future", "late", "suffix"])
def test_only_earlier_member_context_may_supply_an_uncited_identifier(case):
    quote = "本项目已上线。"
    intro = row("intro", "user", "项目 HX731。", turn_id="intro")
    event = row("result", "user", quote)
    messages = [intro, event]
    if case in {"agent", "tool"}:
        intro["role"] = case
    elif case == "other_session":
        intro["conversation_key"] = "elsewhere"
    elif case == "future":
        intro["chat_time"] = "2027-01-01T00:00:00Z"
    elif case == "late":
        messages.reverse()
    else:
        event["content"] += intro["content"]
        messages = [event]
    assert not extract(messages, quote, "HX731 已上线。")["drafts"]


@pytest.mark.parametrize("kind", ["timeline", "decision", "experience"])
@pytest.mark.parametrize("value", ["900", "src/report.py"])
def test_background_cannot_supply_an_uncited_quantity_or_path(kind, value):
    quote = "本项目已完成导出。"
    messages = [row("result", "user", f"项目 HX731。旧配置 {value}。{quote}")]
    result = extract(messages, quote, f"HX731 已完成导出 {value}。", kind)
    if kind == "timeline":
        assert not result["drafts"]
    else:
        assert result["drafts"][0]["content"] == quote
        assert value in result["draft_notes"][0]["unwitnessed"]


@pytest.mark.parametrize("kind", ["timeline", "decision", "experience"])
def test_identifier_cannot_expand_to_a_different_code_in_the_draft(kind):
    quote = "本项目的导出功能已上线。"
    messages = [row("result", "user", "项目 HX731。" + quote)]
    result = extract(messages, quote, "HX731_B 的导出功能已上线。", kind)
    assert all("HX731_B" not in d["content"] for d in result["drafts"])


def test_background_version_cannot_become_the_selected_value():
    quote = "决定继续使用当前数据库。"
    messages = [row("result", "user", "曾评估过 PG17。" + quote)]
    result = extract(messages, quote, "决定使用 PG17。", "decision")
    assert result["drafts"][0]["content"] == quote


def test_timeline_prompt_separates_project_name_from_old_setting():
    quote = "已将配置改成 2。"
    messages = [row("result", "user", "项目 HX731。原上限是 3。" + quote)]
    item = {
        "kind": "timeline",
        "message_id": "result",
        "quote": quote,
        "content": "HX731 已从 3 改为 2。",
    }
    writer = Writer({"episode_summary": "配置更新", "drafts": [item]})
    result = extract_episode(writer, {"id": "ep"}, messages, entry_types=["timeline"])
    assert not result["drafts"]
    prompt = timeline.prompt({})
    assert "project identifier" in prompt
    assert "previous setting" in prompt


def test_project_context_does_not_turn_a_question_into_a_decision():
    quote = "本项目如何发布？"
    messages = [row("result", "user", "项目 HX731。" + quote)]
    result = extract(messages, quote, "HX731 统一自动发布。", "decision")
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "not_a_decision_statement"


def test_project_code_outside_the_reading_window_cannot_supply_scope():
    quote = "本项目已恢复服务。"
    messages = [
        row("intro", "user", "项目 HX731。", turn_id="intro"),
        row("result", "user", quote),
    ]

    raw = {
        "kind": "timeline",
        "content": "HX731 已恢复服务。",
        "message_id": "result",
        "quote": quote,
    }
    drafts, notes = _verify_drafts(
        [raw], {"id": "ep"}, messages, [], [], visible_text={"result": quote}
    )
    assert not drafts and notes[0]["reason"] == "timeline_unwitnessed_value"


@pytest.mark.parametrize(
    ("kind", "quote", "content"),
    [
        ("timeline", "今天本项目已完成部署。", "青桐离线导出项目（代号 HX731）已完成部署。"),
        (
            "decision",
            "本项目的目标是支持离线导出。",
            "评审决定：本项目（HX731）的目标是支持离线导出。",
        ),
        ("experience", "分批回放能避免超时。", "青桐项目 (HX731) 通过分批回放避免超时。"),
    ],
)
def test_parenthetical_project_code_survives_rewording_of_the_name(kind, quote, content):
    messages = [
        row("intro", "user", "项目背景：青桐离线导出项目，代号 HX731。", turn_id="intro"),
        row("result", "user", quote),
    ]
    (draft,) = extract(messages, quote, content, kind)["drafts"]
    assert (draft["content"], draft["quote"]) == (content, quote)


def test_decision_can_expand_a_reference_with_a_parenthetical_description():
    intro = "青桐离线导出项目，代号 HX731，面向弱网仓库"
    quote = "评审已决定，本项目的目标是支持离线导出。"
    content = f"评审已决定：本项目（{intro}）的目标是支持离线导出。"
    messages = [
        row("intro", "user", intro, turn_id="intro"),
        row("result", "user", quote),
    ]
    (draft,) = extract(messages, quote, content, "decision")["drafts"]
    assert (draft["content"], draft["quote"]) == (content, quote)


@pytest.mark.parametrize(("pause", "retained"), [(12, True), (13, False)])
def test_rollout_history_checks_the_project_label_separately_from_the_percentage(pause, retained):
    intro = "The project code is QT812."
    stopped = "This project paused rollout at 12%."
    resumed = "This project resumed rollout to 25%."
    messages = [
        row(mid, "user", text, turn_id=mid, message_seq=index)
        for index, (mid, text) in enumerate(
            [("intro", intro), ("pause", stopped), ("resume", resumed)], 1
        )
    ]
    drafts = [
        {
            "kind": "timeline",
            "message_id": "pause",
            "quote": stopped,
            "content": f"QT812 paused rollout at {pause}%.",
        },
        {
            "kind": "timeline",
            "message_id": "resume",
            "quote": resumed,
            "content": "QT812 resumed rollout to 25%.",
        },
    ]
    writer = Writer({"episode_summary": "Rollout", "drafts": drafts})
    result = extract_episode(writer, {"id": "ep"}, messages, entry_types={"timeline"})
    expected = drafts if retained else drafts[1:]
    assert [(d["content"], d["quote"]) for d in result["drafts"]] == [
        (d["content"], d["quote"]) for d in expected
    ]
    assert [n["reason"] for n in result["draft_notes"]] == (
        [] if retained else ["timeline_unwitnessed_value"]
    )


@pytest.mark.parametrize("separate", [False, True])
def test_rollout_version_in_a_visible_project_name_preserves_a_short_pause_quote(separate):
    intro = "云桥服务 V2.0 发布记录。"
    quote = "当前已放量至 12%，因告警暂停"
    messages = [row("result", "user", intro + quote)]
    if separate:
        messages = [row("intro", "user", intro, turn_id="intro"), row("result", "user", quote)]
    content = "云桥服务 V2.0 因告警暂停放量，当前进度 12%。"
    (draft,) = extract(messages, quote, content)["drafts"]
    assert draft["content"] == content
    assert draft["quote"] == quote
    (ref,) = draft["source_refs"]
    assert messages[-1]["content"][ref["start"] : ref["end"]] == quote


@pytest.mark.parametrize(
    ("intro", "content"),
    [
        ("云桥服务 V2.0", "云桥服务 V3.0 在 12% 暂停。"),
        ("云桥服务 V2.0", "云桥服务 V2.0 在 15% 暂停。"),
        ("云桥服务 V2.0", "云桥服务 V2.0 在 12% 暂停，失败 0 次。"),
        ("云桥服务 V2.0", "迁移到 V2.0，已暂停。"),
        ("云桥服务 V2.0 和 V3.1", "云桥服务 V2.0 在 12% 暂停。"),
        ("云桥服务 V2.0.1", "云桥服务 V2.0 在 12% 暂停。"),
    ],
)
def test_version_label_never_supplies_an_outcome_or_ambiguous_scope(intro, content):
    quote = "当前已放量至 12%，因告警暂停"
    assert not extract([row("result", "user", intro + "。" + quote)], quote, content)["drafts"]


@pytest.mark.parametrize(
    ("label", "progress", "accepted"),
    [
        ("HX731 V2.0", "12%", True),
        ("HX731 V2.0", "15%", False),
        ("HX731 V2.0", "12%，失败 0 次", False),
        ("HX732 V2.0", "12%", False),
        ("HX731 V2.1", "12%", False),
    ],
)
def test_project_code_and_version_do_not_supply_rollout_values(label, progress, accepted):
    quote = "已暂停放量，进度 12%。"
    messages = [
        row("intro", "user", "HX731 V2.0 发布记录。", turn_id="intro"),
        row("result", "user", quote),
    ]
    content = f"{label} 已暂停放量，进度 {progress}。"
    drafts = extract(messages, quote, content)["drafts"]
    assert bool(drafts) is accepted
