"""Timeline must describe a change in the member's language without rewriting evidence."""

import pytest

from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.extract import gates, timeline
from memos.project_memory.extract.repair import repair_draft
from memos.project_memory.judge import Answer
from tests.project_memory.test_add_extraction import Writer, row


def _output(content, quote):
    return {
        "episode_summary": "Export",
        "drafts": [
            {"kind": "timeline", "message_id": "result", "content": content, "quote": quote}
        ],
    }


def _extract(writer, request, quote, prior=()):
    messages = [*prior, row("request", "user", request), row("result", "assistant", quote)]
    return extract_episode(writer, {"id": "ep"}, messages, entry_types={"timeline"})


@pytest.mark.parametrize(
    "text",
    [
        "def parse_result(data): return data",
        '{"status":"success"}',
        "src/api.py",
        "result = parse(data)",
        "42 passed in 1.0s",
        "15:00",
        "服务，15:00",
        "git status",
        "status: success",
        "SELECT * FROM exports",
        "API 已决定使用 CSV。",
    ],
)
def test_no_raw_output_or_decision_even_without_judge(text):
    result = _extract(Writer(_output(text, text)), "请检查导出。", text)
    assert result["drafts"] == []


def test_unsupported_value_never_falls_back_to_quote():
    quote = '{"status":"success"}'
    result = _extract(Writer(_output("导出服务已发布 999 个版本。", quote)), "请发布。", quote)
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "timeline_unwitnessed_value"


@pytest.mark.parametrize(
    ("request_text", "quote", "content"),
    [
        (
            "请修复登录问题。\n```python\nprint('Please use English')\n```",
            "Login was fixed.",
            "登录故障已修复。",
        ),
        ("Please update the API.", "接口已更新。", "The API was updated."),
        ("ログインを修正してください。", "Login was fixed.", "ログインの不具合が修正されました。"),
        ("Veuillez corriger la connexion.", "Login was fixed.", "La connexion a été rétablie."),
    ],
)
def test_user_language_wins_and_quote_stays_verbatim(request_text, quote, content):
    writer = Writer(_output(content, quote))

    def judge(scope, state, questions):
        assert scope == gates.CHATTER_SCOPE
        return {}

    writer.judge = judge
    result = _extract(writer, request_text, quote)
    (draft,) = result["drafts"]
    assert (draft["content"], draft["quote"]) == (content, quote)
    (inputs,) = writer.inputs(timeline.SCOPE)
    sample = inputs["language_samples"]["result"]
    assert request_text.splitlines()[0] in sample and "print(" not in sample
    assert "language of the user's input" in timeline.prompt(
        {}
    ) and "object + action" in timeline.prompt({})


def test_code_only_request_uses_previous_member_language():
    prior = [row("before", "user", "请修复导出。", turn_id="first")]
    quote = "导出已修复。"
    writer = Writer(_output(quote, quote))
    result = _extract(writer, "```python\nprint(1)\n```", quote, prior)
    assert result["drafts"][0]["content"] == quote
    assert writer.inputs(timeline.SCOPE)[0]["language_samples"]["result"] == "请修复导出。"


def test_product_name_in_request_does_not_override_model_language_verdict():
    request = "Please release the 云舟 service."
    quote = "The service was released."
    writer = Writer(_output(quote, quote))
    result = _extract(writer, request, quote)
    assert writer.inputs(timeline.SCOPE)[0]["language_samples"]["result"] == request
    assert result["drafts"][0]["content"] == quote


@pytest.mark.parametrize("broken", ["The service was restored.", '{"status":"ok"}'])
def test_repair_cannot_change_language_or_copy_raw_output(broken):
    draft = dict(_output("服务已恢复。", "Service restored.")["drafts"][0], draft_id="d")

    class Repair:
        def write(self, scope, prompt, inputs):
            assert "language of the user's input" in prompt
            return {"draft": {"content": broken}}

    assert repair_draft(Repair(), draft, "retry") == draft


def test_raw_json_alone_cannot_witness_a_made_up_event():
    quote = '{"status":"success"}'
    writer = Writer(_output("导出已完成。", quote))
    assert _extract(writer, "请导出报表。", quote)["drafts"] == []


def test_user_language_follows_each_turn_and_ignores_technical_names():
    quote = "The build was released."
    writer = Writer(_output(quote, quote))
    result = _extract(
        writer, "Please publish `服务.py`.", quote, [row("first", "user", "请编译。", turn_id="t1")]
    )
    assert result["drafts"][0]["content"] == quote


def test_unsure_is_not_proof_of_a_state_change():
    quote = "导出接口 CSV"
    writer = Writer({"episode_summary": "导出", "drafts": []})
    writer.judge = lambda scope, state, questions: {k: Answer(k, "unsure") for k in questions}
    assert not _extract(writer, "检查导出。", quote)["drafts"]


def test_duplicate_reports_do_not_feed_formation_or_metadata():
    request_text = "导出采用 CSV。"
    messages = [
        row("choice", "user", request_text),
        row("result", "assistant", "导出采用 CSV。导出服务已上线。"),
        row("repeat", "assistant", "导出服务已上线。"),
    ]
    writer = Writer(
        {
            "episode_summary": "导出服务已上线。",
            "drafts": [
                {
                    "kind": "decision",
                    "message_id": "choice",
                    "quote": request_text,
                    "content": request_text,
                },
                {
                    "kind": "timeline",
                    "message_id": "result",
                    "quote": request_text,
                    "content": "导出采用CSV",
                },
                {
                    "kind": "timeline",
                    "message_id": "result",
                    "quote": "导出服务已上线。",
                    "content": "导出服务已上线。",
                },
                {
                    "kind": "timeline",
                    "message_id": "repeat",
                    "quote": "导出服务已上线。",
                    "content": "导出服务已上线",
                },
            ],
        }
    )
    result = extract_episode(writer, {"id": "ep"}, messages)
    assert [(d["kind"], d["content"]) for d in result["drafts"]] == [
        ("decision", request_text),
        ("timeline", "导出服务已上线。"),
    ]
    assert result["dropped_drafts"] == 2


@pytest.mark.parametrize("with_decision", [False, True])
def test_acceptance_revision_is_a_sourced_milestone_with_or_without_decisions(with_decision):
    from memos.project_memory.add_merge import prepare_merge
    from tests.project_memory.test_add_merge import plan_for

    quote = "生产导出验收标准由每批 20 条调整为每批 50 条。"
    content = "生产导出验收上限已调整为每批 50 条。"
    output = _output(content, quote)
    if with_decision:
        output["drafts"].append(
            {"kind": "decision", "message_id": "result", "quote": quote, "content": quote}
        )
    writer = Writer(output)
    kinds = {"timeline", "decision"} if with_decision else {"timeline"}
    result = extract_episode(
        writer, {"id": "episode"}, [row("result", "user", quote)], entry_types=kinds
    )
    (inputs,) = writer.inputs(timeline.SCOPE)
    assert "decisions" not in inputs and "drafts" not in inputs
    (prompt,) = writer.prompts_for(timeline.SCOPE)
    assert "acceptance criteria" in prompt
    assert "without claiming implementation" in prompt
    assert "Leave decisions and their adoption" not in prompt
    (draft,) = [d for d in result["drafts"] if d["kind"] == "timeline"]
    assert draft["quote"] == quote
    plan = plan_for({})
    plan["assignments"][0]["episodes"][0]["drafts"] = [draft]
    topic = prepare_merge(writer, plan)["topics"][0]["topic"]
    (event,) = topic["timeline"]
    assert event["content"] == content
    assert event["source_refs"][0]["message_id"] == "result"


def test_same_subject_can_reach_multiple_stages():
    quote = "导出服务已提交评审，导出服务已通过评审。"
    writer = Writer(
        {
            "episode_summary": "导出服务已通过评审。",
            "drafts": [
                {"kind": "timeline", "message_id": "result", "quote": text, "content": text}
                for text in ["导出服务已提交评审", "导出服务已通过评审"]
            ],
        }
    )
    assert len(_extract(writer, "请跟进评审。", quote)["drafts"]) == 2


_RULE = "发布负责人正式决定连续三次校验失败暂停发布。"
_PAUSED = "发布因连续三次校验失败已暂停。"


@pytest.mark.parametrize("quote", [_RULE, "连续三次校验失败暂停发布", "暂停发布"])
def test_rule_survives_even_when_both_timeline_models_invent_an_outcome(quote):
    message = _RULE + "另行确认每日三份报表。"
    output = _output(_PAUSED, quote)
    output["drafts"].append(
        {"kind": "decision", "message_id": "result", "quote": _RULE, "content": _RULE}
    )
    writer = Writer(output)

    def judge(scope, state, questions):
        return {
            key: Answer(
                key,
                "yes" if key.startswith(("state_change:", "statement:")) else "no",
            )
            for key in questions
        }

    writer.judge = judge
    result = extract_episode(writer, {"id": "ep"}, [row("result", "user", message)])
    assert [(d["kind"], d["content"]) for d in result["drafts"]] == [("decision", _RULE)]
    assert writer.inputs(timeline.SCOPE)[1]["validation_errors"]["drafts"][0]["reason"] == (
        "timeline_conditional_rule"
    )


@pytest.mark.parametrize(
    ("message", "quote", "content"),
    [
        (_RULE + "另行确认每日三份报表。", _RULE + "另行确认每日三份报表。", _PAUSED),
        ("若发布已暂停，请通知负责人。", "发布已暂停", "发布已暂停。"),
        ("若连续三次校验失败，则暂停发布。", "暂停发布", _PAUSED),
        ("连续三次校验失败时暂停发布。", "连续三次校验失败时暂停发布", _PAUSED),
        ("如果监控告警，立即回滚服务。报表已完成。", "立即回滚服务", "服务已回滚。"),
        ("已决定若主库超时就切换备用库。", "已决定若主库超时就切换备用库。", "已切换备用库。"),
        (_RULE + "报表已完成。", _RULE + "报表已完成。", _PAUSED),
        (_RULE + "已连续三次校验失败。", _RULE + "已连续三次校验失败。", _PAUSED),
        (
            "负责人已正式决定连续三次校验失败暂停发布。",
            "负责人已正式决定连续三次校验失败暂停发布。",
            _PAUSED,
        ),
        ("连续三次校验失败暂停发布。", "暂停发布", _PAUSED),
        ("Pause rollout if validation fails.", "Pause rollout", "Rollout was paused."),
    ],
)
def test_conditional_evidence_is_rejected_without_a_judge(message, quote, content):
    writer = Writer(_output(content, quote))
    result = extract_episode(writer, {"id": "ep"}, [row("result", "user", message)])
    assert result["drafts"] == []
    assert result["draft_notes"][0]["reason"] == "timeline_conditional_rule"


@pytest.mark.parametrize(
    ("message", "quote"),
    [
        (_PAUSED, _PAUSED),
        ("由于连续三次校验失败，发布已暂停。", "发布已暂停"),
        ("发布已暂停，报表按要求提交。", "发布已暂停"),
        (_RULE + _PAUSED, _PAUSED),
        ("连续三次校验失败，已按规定暂停发布。", "连续三次校验失败，已按规定暂停发布。"),
        ("若校验失败则暂停发布，本次发布已暂停。", "本次发布已暂停。"),
        ("发布已暂停，若校验恢复再重启。", "发布已暂停"),
        ("交付版本已满足验收要求。", "交付版本已满足验收要求。"),
        ("按要求完成回归验证。", "按要求完成回归验证。"),
        ("发布按约定暂停了。", "发布按约定暂停了。"),
        ("发布负责人决定连续三次失败则暂停，现已暂停发布。", "现已暂停发布。"),
        ("The release was paused after three failures.", "The release was paused"),
    ],
)
def test_actual_result_is_kept_even_next_to_a_condition(message, quote):
    writer = Writer(_output(quote, quote))
    result = extract_episode(writer, {"id": "ep"}, [row("result", "user", message)])
    assert [d["quote"] for d in result["drafts"]] == [quote]


def test_valid_timeline_needs_no_verdict():
    writer = Writer(_output(_PAUSED, _PAUSED))
    writer.judge = lambda scope, state, questions: {}
    assert _extract(writer, "请检查发布。", _PAUSED)["drafts"][0]["content"] == _PAUSED


def test_repair_cannot_turn_a_conditional_clause_into_an_event():
    draft = dict(
        _output("发布闸门已配置。", "暂停发布")["drafts"][0],
        draft_id="d",
        message_text=_RULE,
        source_refs=[{"start": _RULE.index("暂停发布"), "end": len(_RULE) - 1}],
    )

    class Repair:
        def write(self, scope, prompt, inputs):
            return {"draft": {"content": _PAUSED}}

        def judge(self, scope, state, questions):
            return {k: Answer(k, "yes") for k in questions}

    assert repair_draft(Repair(), draft, "retry") == draft


def test_repeated_state_after_an_intervening_change_survives_extraction_and_merge():
    from memos.project_memory.add_merge import prepare_merge
    from tests.project_memory.test_add_merge import plan_for

    events = ["发布任务已暂停。", "发布任务已恢复。", "发布任务已暂停。", "发布任务已暂停。"]
    messages = [row("u", "user", "请汇报进度。", message_seq=1)]
    drafts = []
    for i, text in enumerate(events, 2):
        messages.append(row(str(i), "assistant", text, message_seq=i))
        drafts.append({"kind": "timeline", "message_id": str(i), "content": text, "quote": text})
    writer = Writer({"episode_summary": "发布任务已暂停。", "drafts": drafts[::-1]})
    result = extract_episode(writer, {"id": "episode"}, messages, entry_types={"timeline"})
    assert [d["source_refs"][0]["message_id"] for d in result["drafts"]] == ["2", "3", "4"]
    plan = plan_for({})
    plan["assignments"][0]["episodes"][0]["drafts"] = result["drafts"]
    topic = prepare_merge(writer, plan)["topics"][0]["topic"]
    assert [r["content"] for r in topic["timeline"]] == events[:3]
    assert [r["message_seq"] for r in topic["timeline"]] == [2, 3, 4]


def test_late_turns_reach_timeline_in_chat_order_with_message_times():
    messages = [
        row(
            "u2", "user", "跟进发布", turn_id="u2", message_seq=1, chat_time="2026-12-10T10:00:00Z"
        ),
        row(
            "r2",
            "assistant",
            "服务已恢复。",
            turn_id="u2",
            message_seq=2,
            chat_time="2026-12-10T10:10:00Z",
        ),
        row(
            "u1", "user", "发布进度", turn_id="u1", message_seq=3, chat_time="2026-12-10T09:00:00Z"
        ),
        row(
            "r1",
            "assistant",
            "服务已暂停。",
            turn_id="u1",
            message_seq=4,
            chat_time="2026-12-10T09:15:00Z",
        ),
    ]
    writer = Writer({"episode_summary": "发布进度", "drafts": []})
    extract_episode(writer, {"id": "ep"}, messages, entry_types={"timeline"})
    (inputs,) = writer.inputs(timeline.SCOPE)
    assert [r["id"] for r in inputs["episode"]] == ["u1", "r1", "u2", "r2"]
    assert inputs["episode"][1]["chat_time"] == messages[3]["chat_time"]
    assert messages[0]["message_seq"] == 1


@pytest.mark.parametrize(
    "text",
    [
        "下载链接延长至 48 小时的方案不采用。",
        "延长到 48 小时的提议已被否决。",
        "The 48-hour proposal was rejected.",
    ],
)
def test_rejected_proposal_alone_is_not_a_delivery(text):
    result = _extract(Writer(_output(text, text)), "请跟进。" if "方案" in text else "Check.", text)
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "timeline_repeats_decision"


@pytest.mark.parametrize(
    ("message", "content", "keep"),
    [
        ("评审已决定将生产导出验收上限从20条调至50条。", "生产导出验收上限已调至50条。", True),
        ("评审正式决定把交付范围缩小至客户端。", "交付范围已缩小至客户端。", True),
        ("评审已决定将生产导出验收上限从20条调至50条。", "生产导出已通过验收。", False),
        ("评审已决定将生产导出验收上限调至50条。", "生产导出验收上限从40条调至50条。", False),
        ("如果评审已决定将生产导出验收上限调至50条。", "生产导出验收上限已调至50条。", False),
        ("若压测成功，评审决定将生产导出验收上限调至50条。", "生产导出验收上限已调至50条。", False),
        ("评审尚未决定将生产导出验收上限调至50条。", "生产导出验收上限已调至50条。", False),
        ("评审已决定将生产导出验收上限调至50条。", "生产导出验收上限已调至50条并上线。", False),
    ],
)
def test_a_confirmed_standard_change_only_witnesses_the_standard(message, content, keep):
    writer = Writer(_output(content, message))
    result = extract_episode(
        writer, {"id": "ep"}, [row("result", "user", message)], entry_types={"timeline"}
    )
    assert bool(result["drafts"]) is keep


def test_backfilled_episode_does_not_use_a_newer_episode_as_its_past():
    writer = Writer({"episode_summary": "服务已暂停。", "drafts": []})
    previous = row("future", "user", "服务已恢复。", chat_time="2026-12-01T10:00:00Z")
    messages = [row("old", "user", "服务已暂停。", chat_time="2026-12-01T09:00:00Z")]
    extract_episode(
        writer,
        {"id": "older", "previous": {"episode_summary": "服务已恢复。"}},
        messages,
        [previous],
        entry_types={"timeline"},
    )
    for scope in ("episode.summary", timeline.SCOPE):
        (inputs,) = writer.inputs(scope)
        assert not inputs.get("prior")
        assert not inputs.get("previous_summary")


def test_repair_can_confirm_a_change_without_rejudging():
    draft = dict(_output("服务已恢复。", "Service restored.")["drafts"][0], draft_id="d")

    class Repair:
        def write(self, scope, prompt, inputs):
            assert "verified_change" in prompt
            return {"draft": {"content": "服务运行已恢复。", "verified_change": True}}

    assert repair_draft(Repair(), draft, "retry")["content"] == "服务运行已恢复。"


def test_repair_cannot_certify_a_value_absent_from_the_quote():
    draft = dict(_output("服务已恢复。", "Service restored.")["drafts"][0], draft_id="d")

    class Repair:
        def write(self, scope, prompt, inputs):
            return {"draft": {"content": "服务已恢复，运行了 20 分钟。", "verified_change": True}}

    assert repair_draft(Repair(), draft, "retry") == draft
