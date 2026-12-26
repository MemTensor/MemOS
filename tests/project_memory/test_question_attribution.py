"""A request for an approver cannot serve as that member's endorsement."""

import pytest

from memos.project_memory.add_extraction import extract_episode
from tests.project_memory.test_add_extraction import Writer, row


def extract(question, reply, decision_quote, progress_quote):
    messages = [row("m", "user", question), row("a", "assistant", reply)]
    drafts = [
        {"kind": "decision", "message_id": "m", "quote": decision_quote, "content": decision_quote},
        {"kind": "timeline", "message_id": "a", "quote": progress_quote, "content": progress_quote},
    ]
    return extract_episode(
        Writer({"episode_summary": "Review", "drafts": drafts}),
        {"id": "e"},
        messages,
        entry_types={"decision", "timeline"},
    )["drafts"]


@pytest.mark.parametrize(
    ("question", "reply", "span"),
    [
        ("回调时限是多少秒？由谁确认？", "回调上限是40秒，是小李确认的。", "回调上限是40秒"),
        (
            "回调上限是40秒吗，谁批准的？",
            "回调上限由小李批准为40秒。",
            "回调上限由小李批准为40秒。",
        ),
        (
            "Who approved the 40 second limit?",
            "Sam approved the 40 second limit.",
            "Sam approved the 40 second limit.",
        ),
    ],
)
def test_asking_who_approved_does_not_authorize_decisions(question, reply, span):
    assert [d["kind"] for d in extract(question, reply, question, span)] == ["timeline"]


def test_mixed_message_preserves_member_commitment_and_agent_execution():
    statement = "我也确认回调上限为40秒。"
    result = "新配置已经发布至生产环境。"
    drafts = extract(statement + "之前谁确认的？", "之前由小李确认。" + result, statement, result)
    assert {d["kind"]: d["quote"] for d in drafts} == {"decision": statement, "timeline": result}


def test_execution_after_lookup_is_still_progress():
    question = "谁批准了新配置？"
    result = "新配置已经部署。"
    drafts = extract(question, "小李批准的。" + result, "谁批准", result)
    assert [(d["kind"], d["quote"]) for d in drafts] == [("timeline", result)]


def test_question_summary_and_reanchored_answer_are_not_confirmations():
    question = "回调等待上限是多少？由谁确认？"
    reply = "等待上限是40秒，是小李确认的。"
    output = {
        "episode_summary": "询问回调上限及确认人",
        "drafts": [
            {
                "kind": "decision",
                "message_id": "m",
                "quote": question,
                "content": "询问回调上限及确认人。",
            },
            {
                "kind": "decision",
                "message_id": "a",
                "quote": reply,
                "content": "回调上限为40秒。",
                "context": [{"message_id": "m", "quote": question}],
            },
            {
                "kind": "timeline",
                "message_id": "a",
                "quote": reply,
                "content": "回调上限确认为40秒。",
            },
        ],
    }
    result = extract_episode(
        Writer(output),
        {"id": "e"},
        [row("m", "member", question), row("a", "agent", reply)],
        entry_types={"decision", "timeline"},
    )
    assert [d["kind"] for d in result["drafts"]] == ["timeline"]


@pytest.mark.parametrize(
    "rule", ["谁批准谁负责上线。", "Anyone who approved the change must sign."]
)
def test_approver_responsibility_is_not_an_authorship_lookup(rule):
    result = "Release notes published."
    drafts = extract(rule, result, rule, result)
    assert any(d["kind"] == "decision" for d in drafts)


def test_following_attribution_does_not_cancel_execution():
    question = "谁批准了新配置？"
    result = "新配置已部署"
    drafts = extract(question, result + "，小李批准的。", question, result)
    assert [d["quote"] for d in drafts] == [result]


def test_approval_query_does_not_hide_a_verified_deployment():
    question = "由谁批准？"
    result = "已确认生产配置部署完成。"
    drafts = extract(question, "小李批准的。" + result, question, result)
    assert [d["quote"] for d in drafts] == [result]


@pytest.mark.parametrize(
    ("question", "reply", "span"),
    [
        (
            "Could you tell me who approved the timeout?",
            "Pat approved the timeout.",
            "Pat approved the timeout.",
        ),
        ("Please confirm who signed off on this", "Pat signed off.", "Pat signed off."),
        ("Who approved the 2.5s timeout?", "Pat approved the 2.5s timeout.", "2.5s timeout"),
        ("Who approved config.yaml?", "Pat approved config.yaml.", "config.yaml"),
        ("谁批准的？", "主题采用暗色模式，由小李批准。", "暗色模式"),
        ("这个规则谁是决策人？", "规则是小李决定的。", "规则是小李决定的。"),
    ],
)
def test_indirect_approver_and_clipped_text_answers(question, reply, span):
    assert [d["kind"] for d in extract(question, reply, question, span)] == ["timeline"]


@pytest.mark.parametrize(
    "result",
    [
        "Deployment v2.4 completed after tests confirmed no regressions.",
        "回归测试由 QA 确认通过。",
        "小李批准的配置已部署到生产环境。",
    ],
)
def test_confirmed_execution_remains_a_result(result):
    question = "谁批准了新配置？"
    drafts = extract(question, result, question, result)
    assert [d["quote"] for d in drafts] == [result]


@pytest.mark.parametrize("result", ["新配置已暂停发布。", "回滚脚本已写好。", "部署已恢复。"])
@pytest.mark.parametrize("first", [True, False])
def test_approver_in_neighboring_clause_does_not_erase_other_progress(result, first):
    question = "谁批准了新配置？"
    result = result.rstrip("。")
    answer = ("小李批准的，" + result if first else result + "，小李批准的") + "。"
    drafts = extract(question, answer, question, result)
    assert [(d["kind"], d["quote"]) for d in drafts] == [("timeline", result)]


@pytest.mark.parametrize("question", ["请问谁批准的", "Can you confirm who approved the release."])
def test_explicit_lookup_without_question_mark(question):
    answer = "Pat approved the release."
    assert [d["kind"] for d in extract(question, answer, question, answer)] == ["timeline"]


@pytest.mark.parametrize("question", ["谁定位了该问题？", "谁定制的接口？", "谁定义的字段？"])
def test_unrelated_questions_do_not_trigger_the_approval_filter(question):
    from memos.project_memory.extract.soft import approver_lookup

    assert not approver_lookup(question)


def test_agreement_before_unpunctuated_followup_is_still_a_decision():
    rule = "我同意上限40秒"
    drafts = extract(rule + " 之前谁确认的？", "小李确认的。", rule, "小李确认的。")
    assert any(d["kind"] == "decision" and d["quote"] == rule for d in drafts)


def test_complete_quote_including_a_new_pause_remains_progress():
    question = "谁批准了新配置？"
    reply = "小李批准的，新配置已暂停发布。"
    drafts = extract(question, reply, question, reply)
    assert [d["kind"] for d in drafts] == ["timeline"]
