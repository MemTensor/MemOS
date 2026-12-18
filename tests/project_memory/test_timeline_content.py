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
    writer = Writer(_output(quote, quote), _output(content, quote))

    def judge(scope, state, questions):
        if scope == gates.CHATTER_SCOPE:
            return {}
        if scope != gates.TIMELINE_SCOPE:
            return {k: Answer(k, "yes") for k in questions}
        item = state["drafts"][0]
        assert request_text.splitlines()[0] in item["user_language_sample"]
        assert "print(" not in item["user_language_sample"]
        return {k: Answer(k, "yes" if item["content"] == content else "no") for k in questions}

    writer.judge = judge
    result = _extract(writer, request_text, quote)
    (draft,) = result["drafts"]
    assert (draft["content"], draft["quote"]) == (content, quote)
    assert len(writer.inputs(timeline.SCOPE)) == 2
    assert "validation_errors" in writer.inputs(timeline.SCOPE)[1]
    for prompt in [timeline.prompt({}), gates.TIMELINE_QUESTION]:
        assert "用户输入的语种" in prompt
        assert "对象 + 动作" in prompt


def test_code_only_request_uses_previous_member_language():
    prior = [row("before", "user", "请修复导出。", turn_id="first")]
    quote = "Export was fixed."
    writer = Writer(_output(quote, quote), _output("导出已修复。", quote))
    result = _extract(writer, "```python\nprint(1)\n```", quote, prior)
    assert result["drafts"][0]["content"] == "导出已修复。"


@pytest.mark.parametrize("broken", ["The service was restored.", '{"status":"ok"}'])
def test_repair_cannot_change_language_or_copy_raw_output(broken):
    draft = dict(_output("服务已恢复。", "Service restored.")["drafts"][0], draft_id="d")

    class Repair:
        def write(self, scope, prompt, inputs):
            assert "用户输入的语种" in prompt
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
    writer = Writer(_output(quote, quote))
    writer.judge = lambda scope, state, questions: {k: Answer(k, "unsure") for k in questions}
    assert not _extract(writer, "检查导出。", quote)["drafts"]


@pytest.mark.parametrize("mode", ["legacy", "all"])
def test_duplicate_reports_do_not_feed_formation_or_metadata(monkeypatch, mode):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", mode)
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
    "text", ["下载链接延长至 48 小时的方案不采用。", "The 48-hour proposal was rejected."]
)
def test_rejected_proposal_alone_is_not_a_delivery(text):
    result = _extract(Writer(_output(text, text)), "请跟进。" if "方案" in text else "Check.", text)
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "timeline_repeats_decision"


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
