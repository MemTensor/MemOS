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
def test_sourced_report_is_kept_without_regex_filtering(text):
    result = _extract(Writer(_output(text, text)), "请检查导出。", text)
    (draft,) = result["drafts"]
    assert draft["quote"] == draft["content"] == text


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


def test_repeated_reports_retain_their_own_sources_until_retrieval():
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
    assert [(d["kind"], d["source_refs"][0]["message_id"]) for d in result["drafts"]] == [
        ("decision", "choice"),
        ("timeline", "result"),
        ("timeline", "result"),
        ("timeline", "repeat"),
    ]
    assert result["dropped_drafts"] == 0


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


def test_prompt_keeps_conditions_separate_from_reported_events():
    prompt = timeline.prompt({})
    assert "A rule about what to do if a trigger fires is not an event" in prompt
    assert "validation_errors" not in prompt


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
    assert [d["source_refs"][0]["message_id"] for d in result["drafts"]] == ["2", "3", "4", "5"]
    plan = plan_for({})
    plan["assignments"][0]["episodes"][0]["drafts"] = result["drafts"]
    topic = prepare_merge(writer, plan)["topics"][0]["topic"]
    assert [r["content"] for r in topic["timeline"]] == events
    assert [r["message_seq"] for r in topic["timeline"]] == [2, 3, 4, 5]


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


def test_repair_replays_the_original_timeline_without_a_model_call():
    draft = dict(_output("服务已恢复。", "Service restored.")["drafts"][0], draft_id="d")

    class Repair:
        def write(self, scope, prompt, inputs):
            pytest.fail("Timeline insert must not invoke draft repair")

    assert repair_draft(Repair(), draft, "retry") is draft


def test_timeline_revision_keeps_the_report_without_semantic_retries():
    quote = "若校验通过，云堤通道每批从 44 张调到 62 张。"
    content = "云堤通道的验收规则更新为每批 62 张。"
    writer = Writer(_output(content, quote))
    result = _extract(writer, "请确认上限。", quote)
    assert len(writer.inputs(timeline.SCOPE)) == 1
    (report,) = result["drafts"]
    assert (report["quote"], report["content"]) == (quote, content)
    assert not result["draft_notes"]


@pytest.mark.parametrize("fault", ["source", "schema", "parse"])
def test_invalid_timeline_keeps_the_decision_and_makes_one_call(fault):
    from unittest.mock import Mock

    from memos.project_memory.judge import LLMBackend

    report = _output("published", "published")["drafts"][0]
    if fault == "source":
        report["message_id"] = "missing"
    provider = Mock()
    provider.generate.return_value = "invalid json"
    backend = LLMBackend(provider, retries=2)

    class BrokenTimeline(Writer):
        def _answer(self, scope, index):
            if scope == timeline.SCOPE:
                if fault == "parse":
                    return backend.generate(scope, "extract", {})
                return {} if fault == "schema" else {"drafts": [report]}
            return super()._answer(scope, index)

    text = "Use CSV."
    decision = {"kind": "decision", "message_id": "m", "content": text, "quote": text}
    writer = BrokenTimeline({"episode_summary": text, "drafts": [decision]})
    result = extract_episode(
        writer,
        {"id": "e"},
        [row("m", "user", text), row("result", "assistant", "published")],
        entry_types={"decision", "timeline"},
    )
    assert len(writer.inputs(timeline.SCOPE)) == 1
    if fault == "parse":
        provider.generate.assert_called_once()
    assert [d["kind"] for d in result["drafts"]] == ["decision"]
    assert result["draft_notes"]


@pytest.mark.parametrize("attachment", [False, True])
def test_timeline_falls_back_to_a_bounded_real_span_on_an_identified_source(attachment):
    from memos.project_memory.add_commit import _assert_witnesses
    from memos.project_memory.add_limits import LIMITS

    source = "  发布已完成。" + "资料" * LIMITS.quote
    output = _output("发布完成。", "not an exact quote")
    messages = [row("request", "user", "汇报发布进度。"), row("result", "assistant", source)]
    path = "/content"
    if attachment:
        path = "/attachments/0/text"
        output["drafts"][0]["source_path"] = path
        messages[1].update(content="见附件。", attachments=[{"text": source, "status": "done"}])
    writer = Writer(output)
    result = extract_episode(writer, {"id": "e"}, messages, entry_types={"timeline"})
    assert len(writer.inputs(timeline.SCOPE)) == 1
    (draft,) = result["drafts"]
    (ref,) = draft["source_refs"]
    assert ref["source_path"] == path
    assert draft["quote"] == source[ref["start"] : ref["end"]]
    assert draft["quote"].startswith("发布已完成。")
    assert len(draft["quote"]) <= LIMITS.quote
    assert draft["content"] == "发布完成。"
    _assert_witnesses(None, {"id": "e", "messages": messages, "drafts": [draft]})


def test_timeline_fallback_cannot_use_an_unrelated_message_field():
    writer = Writer(_output("发布完成。", "member"))
    writer.answers[0]["drafts"][0]["source_path"] = "/origin_user_id"
    result = _extract(writer, "汇报进度。", "发布情况待确认。")
    assert not result["drafts"]
    assert len(writer.inputs(timeline.SCOPE)) == 1


def test_timeline_does_not_require_decision_origin_or_typed_optional_lists():
    text = "The report was published."
    output = _output(text, text)
    output["drafts"][0].update(origin="adopted", key_values=5, current_state_clues=2)
    result = _extract(Writer(output), "Publish the report.", text)
    (draft,) = result["drafts"]
    assert draft["origin"] == "delegated"
    assert draft["quote"] == text
    assert draft["key_values"] == draft["current_state_clues"] == []
