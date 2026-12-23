import json

import pytest

from memos.project_memory.add_evidence import collect_anchors
from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.judge import Answer, ModelError
from tests.project_memory.helpers import review_reply


class Writer:
    """A fake hub answering each scope on its own: the summary call takes `episode_summary`,
    a kind call takes the drafts of that kind. `retries` answer later calls of any scope, in
    order, so a summary repair does not consume the drafts' answers."""

    review = staticmethod(review_reply)

    def __init__(self, output, *retries):
        self.answers = (output, *retries)
        self.calls = []
        self.prompts = []
        self.served = {}

    def _answer(self, scope, index):
        source = self.answers[min(index, len(self.answers) - 1)]
        if scope == "episode.summary":
            if "episode_summary" not in source:
                return source  # the model's invalid output reaches the caller as it is
            answer = {"episode_summary": source["episode_summary"]}
            if "carry" in source:
                answer["carry"] = source["carry"]
            return answer
        if "drafts" not in source:
            return source
        kind = scope.rsplit(".", 1)[-1]
        return {"drafts": [d for d in source.get("drafts") or [] if d.get("kind") == kind]}

    def write(self, scope, prompt, inputs):
        self.calls.append((scope, inputs))
        self.prompts.append(prompt)
        if scope == "episode.review.experience":
            return self.review(inputs)
        index = self.served.get(scope, 0)
        self.served[scope] = index + 1
        return self._answer(scope, index)

    def inputs(self, scope):
        return [inputs for mine, inputs in self.calls if mine == scope]

    def prompts_for(self, scope):
        return [
            prompt
            for (mine, _), prompt in zip(self.calls, self.prompts, strict=True)
            if mine == scope
        ]


def row(mid, role, content, task="task-current", **extra):
    return {
        "message_id": mid,
        "turn_id": "turn-current",
        "role": role,
        "content": content,
        "origin_task_id": task,
        "origin_user_id": "member",
        "chat_time": "2026-11-19T09:00:00+08:00",
        **extra,
    }


def test_decision_authorization_is_current_task_owned_and_quote_is_exact():
    prior = row("prior", "assistant", "建议使用 PG17", "task-prior")
    current = row("now", "user", "🧪 同意，按 PG17 做", role_id="alice")
    output = {
        "episode_summary": "选择 PG17",
        "drafts": [
            {"kind": "decision", "content": "使用 PG17", "message_id": "prior", "quote": "PG17"},
            {"kind": "decision", "content": "使用 PG16", "message_id": "now", "quote": "PG16"},
            {
                "kind": "decision",
                "content": "使用 PG17",
                "message_id": "now",
                "quote": "按 PG17 做",
                "origin": "adopted",
                "context": [{"message_id": "prior", "quote": "建议使用 PG17"}],
                "reason_quote": "生产版本只能用 PG17",
            },
        ],
    }
    writer = Writer(output)
    result = extract_episode(writer, {"id": "episode"}, [current], [prior])
    assert len(writer.inputs("episode.extract.decision")) == 1
    assert result["extract_status"] == "drafted"
    (draft,) = result["drafts"]
    assert draft["origin_task_id"] == "task-current"
    assert draft["authors"] == ["alice"]
    assert draft["authorizing_evidence_refs"] == [
        {"message_id": "now", "source_path": "/content", "start": 5, "end": 13}
    ]
    assert draft["context_refs"][0]["message_id"] == "prior"
    assert not draft["reason_quote"]


def test_timeline_keeps_turn_attribution_when_the_quote_is_from_another_task():
    member = row("ask", "user", "Update the pool.", "request-task", role_id="alice")
    reply = row("reply", "assistant", "Updated the pool.", "reply-task")
    output = {
        "episode_summary": "Pool update",
        "drafts": [
            {
                "kind": "timeline",
                "content": "Updated the pool.",
                "message_id": "reply",
                "quote": "Updated the pool.",
            }
        ],
    }

    (draft,) = extract_episode(Writer(output), {"id": "episode"}, [member, reply])["drafts"]

    assert draft["origin_task_id"] == draft["sources"][0]["task_id"] == "request-task"
    assert draft["authors"] == ["alice"]
    assert draft["source_refs"][0]["message_id"] == "reply"


def test_truncation_preserves_original_and_revalidates_anchor_source():
    args = '{"file_path":"src/cache.py","text":"' + "x" * 20000 + '"}'
    messages = [
        row("turn-current", "user", "检查缓存"),
        row(
            "a",
            "assistant",
            "",
            tool_calls=[{"function": {"name": "apply_patch", "arguments": args}}],
        ),
        row("tool", "tool", "head " + "y " * 20000 + "tail"),
    ]
    writer = Writer({"episode_summary": "", "drafts": []})
    result = extract_episode(writer, {"id": "episode"}, messages, input_budget=300)
    serialized = json.dumps(writer.inputs("episode.extract.experience")[0])
    assert "src/cache.py" in serialized
    assert len(serialized) < 1500
    assert result["input_truncations"]
    assert messages[1]["tool_calls"][0]["function"]["arguments"] == args
    observed = collect_anchors(messages)
    source = next(anchor for anchor in observed if anchor["path"] == "src/cache.py")
    assert source["operation_status"] == "unknown" and source["strength"] == "weak"
    assert source["status"] == "unresolved"
    (ref,) = source["source_refs"]
    assert args[ref["start"] : ref["end"]] == "src/cache.py"


def test_invalid_model_result_does_not_turn_into_a_skip():
    writer = Writer({"episode_summary": "some text"})
    with pytest.raises(ModelError):
        extract_episode(writer, {"id": "episode"}, [row("msg", "user", "更新项目版本")])


class SoftJudge(Writer):
    """Answers the soft checks by scope; the extraction answers stay in `answers[0]`."""

    def __init__(self, output, answers):
        super().__init__(output)
        self.by_scope = answers
        self.asked = []

    def judge(self, scope, state, questions):
        self.asked.append((scope, state, questions))
        answers = self.by_scope.get(scope, {})
        known = {key: answers[key] for key in questions if key in answers}
        if len(known) < len(questions) and len(answers) == 1:
            # One answer for the scope: the code may key a batched question per draft.
            (only,) = answers.values()
            known.update({key: only for key in questions if key not in known})
        return known


def test_key_tokens_tolerate_written_forms_of_the_same_value():
    from memos.project_memory.add_evidence import unwitnessed_tokens

    assert not unwitnessed_tokens("超时 500ms，阈值 1.0", "超时 500 ms，阈值 1")
    assert unwitnessed_tokens("阈值 1", "阈值 10") == {"1"}


def test_a_path_like_source_path_is_a_hint_and_the_quote_is_found_in_the_attachment():
    message = row(
        "ask",
        "user",
        "按附件里的规范做。",
        role_id="alice",
        attachments=[{"part_index": 1, "type": "file", "filename": "spec.md",
                      "status": "done", "text": "连接池大小固定为 8。"}],
    )  # fmt: skip
    output = {
        "episode_summary": "按规范调池",
        "drafts": [{
            "kind": "decision", "content": "连接池大小固定为 8", "message_id": "ask",
            "source_path": "/content/spec.md", "quote": "连接池大小固定为 8",
        }],
    }  # fmt: skip

    (draft,) = extract_episode(Writer(output), {"id": "e"}, [message])["drafts"]

    assert draft["source_refs"][0]["source_path"] == "/attachments/0/text"


def test_a_member_attachment_statement_authorizes_a_decision():
    message = row(
        "ask",
        "user",
        "按附件里的规范做。",
        role_id="alice",
        attachments=[{"part_index": 1, "type": "file", "filename": "spec.md",
                      "status": "done", "text": "连接池大小固定为 8。"}],
    )  # fmt: skip
    output = {
        "episode_summary": "按规范调池",
        "drafts": [{
            "kind": "decision", "content": "连接池大小固定为 8", "message_id": "ask",
            "source_path": "/attachments/0/text", "quote": "连接池大小固定为 8",
        }],
    }  # fmt: skip

    (draft,) = extract_episode(Writer(output), {"id": "e"}, [message])["drafts"]

    assert draft["origin"] == "member"


def test_a_quote_written_differently_is_still_the_same_statement():
    message = row("ask", "user", "他说：“按 PG17 做”，先把 500 ms 的超时改掉。", role_id="alice")
    output = {
        "episode_summary": "版本与超时",
        "drafts": [{
            "kind": "decision", "content": "按 PG17 做", "message_id": "ask",
            "quote": "按 pg17 做，先把500ms的超时改掉",
        }],
    }  # fmt: skip

    result = extract_episode(Writer(output), {"id": "e"}, [message])

    (draft,) = result["drafts"]
    assert draft["quote"] == message["content"][4:29]


def test_a_reworded_quote_requires_extraction_repair_not_rejudgment():
    message = row("ask", "user", "连接池改成 8 个连接，超时就没了。", role_id="alice")
    output = {
        "episode_summary": "调池",
        "drafts": [{
            "kind": "decision", "content": "连接池 8 个", "message_id": "ask",
            "quote": "把连接池设成 8 个连接",
        }],
    }  # fmt: skip

    judge = SoftJudge(output, {})
    result = extract_episode(judge, {"id": "e"}, [message])
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "quote_not_found"
    assert all(scope == "episode.chatter" for scope, *_ in judge.asked)


@pytest.mark.parametrize("duration", ["500ms", "600ms"])
def test_only_a_missing_value_uses_the_original_quote(duration):
    message = row("one", "user", "超时时间设成 500 毫秒。", role_id="alice")
    output = {
        "episode_summary": "超时时间",
        "drafts": [{
            "kind": "decision", "content": f"超时时间设为 {duration}", "message_id": "one",
            "quote": "超时时间设成 500 毫秒",
        }],
    }  # fmt: skip
    judge = SoftJudge(
        output, {"episode.content.witnessed.decision": {"faithful": Answer("faithful", "yes")}}
    )

    result = extract_episode(judge, {"id": "e"}, [message])

    (draft,) = result["drafts"]
    if duration == "500ms":
        assert draft["content"] == "超时时间设为 500ms"
    else:
        assert draft["content"] == draft["quote"]
        assert any(note["reason"] == "content_replaced_by_quote" for note in result["draft_notes"])
    assert not any("witnessed" in scope for scope, *_ in judge.asked)


def test_validation_witnessed_goes_to_the_model_when_the_words_differ():
    output = _experience_output()
    output["drafts"][0]["card"]["validation"] = "导出用例全部通过"
    judge = SoftJudge(output, {"episode.experience.validation": {"witnessed": Answer("w", "yes")}})

    (draft,) = extract_episode(judge, {"id": "e"}, _experience_rows())["drafts"]

    assert draft["card"]["validation_witnessed"] is True


@pytest.mark.parametrize("role", ["user", "tool"])
def test_adoption_requires_a_prior_assistant_proposal(role):
    writer = Writer(
        {
            "episode_summary": "选择版本",
            "drafts": [
                {
                    "kind": "decision",
                    "content": "使用 PG17",
                    "message_id": "adopt",
                    "quote": "同意",
                    "origin": "adopted",
                    "context": [{"message_id": "earlier", "quote": "建议使用 PG17"}],
                },
            ],
        }
    )
    result = extract_episode(
        writer,
        {"id": "episode"},
        [row("adopt", "user", "同意")],
        [row("earlier", role, "建议使用 PG17", "earlier-task")],
    )
    assert result["drafts"] == []
    assert result["dropped_drafts"] == 1


def test_quote_ref_tolerates_whitespace_layout_but_never_guesses():
    from memos.project_memory.add_evidence import quote_ref

    message = {"message_id": "m1", "content": "早班 6 点发车，\n迟到 10 分钟\n  就取消。"}
    ref = quote_ref(message, "迟到 10 分钟 就取消。")
    assert ref is not None
    assert message["content"][ref["start"] : ref["end"]] == "迟到 10 分钟\n  就取消。"
    assert quote_ref(message, "早班 7 点发车") is None
    repeated = {"message_id": "m2", "content": "好的\n好的"}
    assert quote_ref(repeated, "好的 好的") is not None
    assert quote_ref({"message_id": "m3", "content": "ok  ok"}, "ok") is not None
    assert quote_ref({"message_id": "m4", "content": "a b\na b"}, "a  b") is None


def test_draft_preserves_original_whitespace_in_source_and_reason_quotes():
    source_quote = "Updated the\u00a0connection pool."
    reason_quote = "It was\n  saturated."
    current = [
        row("member", "user", "Update the pool."),
        row(
            "assistant",
            "assistant",
            f"Reason: {reason_quote}",
            tool_calls=[
                {"function": {"name": "record_result", "arguments": f"Result: {source_quote}"}}
            ],
        ),
    ]
    writer = Writer(
        {
            "episode_summary": "Connection pool updated",
            "drafts": [
                {
                    "kind": "timeline",
                    "content": "Connection pool updated",
                    "message_id": "assistant",
                    "source_path": "/tool_calls/0/function/arguments",
                    "quote": "Updated the connection pool.",
                    "reason_quote": "It was saturated.",
                }
            ],
        }
    )

    (draft,) = extract_episode(writer, {"id": "episode"}, current)["drafts"]

    assert draft["quote"] == draft["evidence"][0]["quote"] == source_quote
    assert draft["reason_quote"] == draft["evidence"][1]["quote"] == reason_quote


@pytest.fixture
def decision_instructions():
    from memos.project_memory.add_extraction import extraction_prompt

    return extraction_prompt(("decision", "experience", "timeline"))


def test_extraction_prompt_excludes_reply_style_and_execution_steps(decision_instructions):
    prompt = decision_instructions
    assert ("reply style") in prompt
    assert ("execution steps") in prompt


def test_extraction_prompt_keeps_stated_reasons_and_guides_timeline_and_experience(
    decision_instructions,
):
    prompt = decision_instructions
    assert ("stated rationale in content") in prompt
    assert "withdrawn" in prompt
    assert "检查条件、步骤和验收标准能否指导下次执行" in prompt


def _restated_decision(context):
    return {
        "episode_summary": "dry-run 后不搬 export",
        "drafts": [
            {
                "kind": "decision",
                "content": "月报用不上 export，那份拷贝不再恢复，也不往 ledger 搬。",
                "message_id": "reply",
                "quote": "月报用不上 export，那份拷贝不再恢复，也不往 ledger 搬。",
                "origin": "adopted",
                "context": context,
            }
        ],
    }


def test_agent_restated_decision_is_anchored_to_the_member_instruction():
    member = row("ask", "user", "dry-run 报告出来了，export 在月报里用不上。")
    reply = row(
        "reply", "assistant", "看了报告：月报用不上 export，那份拷贝不再恢复，也不往 ledger 搬。"
    )
    writer = Writer(_restated_decision([{"message_id": "ask", "quote": "export 在月报里用不上"}]))
    (draft,) = extract_episode(writer, {"id": "episode"}, [member, reply])["drafts"]
    assert draft["origin"] == "member"
    assert draft["quote"] == "export 在月报里用不上"
    assert draft["source_refs"][0]["message_id"] == "ask"
    assert draft["authorizing_evidence_refs"] == draft["source_refs"]


def test_agent_decision_without_the_member_instruction_is_still_dropped():
    member = row("ask", "user", "看一下报告。")
    reply = row("reply", "assistant", "月报用不上 export，那份拷贝不再恢复，也不往 ledger 搬。")
    writer = Writer(_restated_decision([]))
    result = extract_episode(writer, {"id": "episode"}, [member, reply])
    assert result["drafts"] == []
    assert result["dropped_drafts"] == 1


def test_delegated_result_cannot_use_a_different_callers_member_witness():
    member = row("ask", "user", "Update the pool.")
    reply = row(
        "reply",
        "assistant",
        "Updated the pool.",
        turn_id="another-turn",
        origin_user_id="other-caller",
    )
    writer = Writer(
        {
            "episode_summary": "Pool update",
            "drafts": [
                {
                    "kind": "timeline",
                    "content": reply["content"],
                    "message_id": "reply",
                    "quote": reply["content"],
                }
            ],
        }
    )
    result = extract_episode(writer, {"id": "episode"}, [member, reply])
    assert result["drafts"] == []
    assert result["dropped_drafts"] == 1


@pytest.mark.parametrize(
    ("content", "quote"),
    [
        # A path-like token at the end of a sentence carries the period in the source.
        ("首行首列作 truthy/falsy 判断", "use the first column as truthy/falsy."),
        (
            "不变量错误需提及 validation/invariants。",
            "errors need to mention validation/invariants.",
        ),
        # The model drops a prefix that the source glues onto the same token.
        ("第 N 个非 skipped/non-todo 失败", "bail on the Nth non-skipped/non-todo failure"),
    ],
)
def test_draft_accepts_path_tokens_across_source_punctuation(content, quote):
    writer = Writer(
        {
            "episode_summary": content,
            "drafts": [
                {"kind": "decision", "content": content, "message_id": "one", "quote": quote}
            ],
        }
    )
    result = extract_episode(writer, {"id": "episode"}, [row("one", "user", quote)])
    assert [draft["content"] for draft in result["drafts"]] == [content]
    assert result["episode_summary"] == content


def test_draft_never_stores_a_path_token_absent_from_the_witness():
    writer = Writer(
        {
            "episode_summary": "改用 src/cache.py",
            "drafts": [
                {
                    "kind": "decision",
                    "content": "改用 src/cache.py",
                    "message_id": "one",
                    "quote": "改用 src/store.py",
                }
            ],
        }
    )
    result = extract_episode(writer, {"id": "episode"}, [row("one", "user", "改用 src/store.py")])
    (draft,) = result["drafts"]
    assert draft["content"] == "改用 src/store.py"
    assert "src/cache.py" not in json.dumps(result["drafts"], ensure_ascii=False)


@pytest.mark.parametrize(
    ("summary", "reason"),
    [
        ("新增 safe_bulk_insert/upsert 两个安全批量接口", "summary_unwitnessed_tokens"),
        ("", "summary_empty"),
    ],
)
def test_retries_invalid_summary_and_keeps_verified_drafts(summary, reason):
    quote = "Add `safe_bulk_insert` and `safe_bulk_upsert` on `Database`."
    repaired = "在 Database 上新增 safe_bulk_insert 和 safe_bulk_upsert 两个安全批量接口"
    writer = Writer(
        {
            "episode_summary": summary,
            "drafts": [
                {
                    "kind": "decision",
                    "content": "新增安全批量接口",
                    "message_id": "one",
                    "quote": quote,
                }
            ],
        },
        {"episode_summary": repaired, "drafts": []},
    )
    result = extract_episode(writer, {"id": "episode"}, [row("one", "user", quote)])
    assert result["episode_summary"] == repaired
    assert [draft["content"] for draft in result["drafts"]] == ["新增安全批量接口"]
    assert len(writer.inputs("episode.summary")) == 2
    feedback = writer.inputs("episode.summary")[1]["validation_errors"]["summary"]
    assert feedback["reason"] == reason
    if summary:
        assert feedback["unwitnessed"] == ["safe_bulk_insert/upsert"]


def test_extraction_summary_leads_with_every_requested_deliverable():
    from memos.project_memory.add_extraction import _EXTRACT

    assert "Start with the requested deliverable" in _EXTRACT
    assert "Name every independent requirement" in _EXTRACT
    assert "retain original identifiers" in _EXTRACT


@pytest.mark.parametrize(
    ("claimed", "source"),
    [
        ("接口 api/v1", "接口 api/v10"),
        ("配置 conf/retry/3", "配置 conf/retry/30"),
        ("存到 ta/bucket", "存到 data/bucket"),
        ("接口 api/v1", "接口 api/v1-beta"),
        ("改 src/a", "改 src/a.py"),
        ("配置 conf/retry/3", "配置 conf/retry/3.5"),
    ],
)
def test_path_tokens_still_need_their_own_boundaries(claimed, source):
    from memos.project_memory.add_evidence import unwitnessed_tokens

    assert unwitnessed_tokens(claimed, source)


def test_summary_stays_empty_when_repairs_exhausted():
    quote = "重试次数改为 10，接口 api/v10，另记 3 次"
    writer = Writer(
        {
            "episode_summary": "重试次数从 10 改为 1 次，接口 api/v1",
            "drafts": [
                {"kind": "decision", "content": "重试 10 次", "message_id": "one", "quote": quote}
            ],
        }
    )
    result = extract_episode(writer, {"id": "episode"}, [row("one", "user", quote)])
    assert result["episode_summary"] == ""
    assert result["extract_status"] == "drafted"
    assert [draft["content"] for draft in result["drafts"]] == ["重试 10 次"]
    assert len(writer.inputs("episode.summary")) == 3
    last = writer.inputs("episode.summary")[2]["validation_errors"]["summary"]
    assert last["unwitnessed"] == ["1", "api/v1"]
    assert result["draft_notes"][-1]["reason"] == "summary_unwitnessed_tokens"


def _timezone_decision(context):
    return {
        "episode_summary": "月报按 UTC+8 切分",
        "drafts": [
            {
                "kind": "decision",
                "content": "月报的月初月末按 UTC+8 切分，不用 UTC。",
                "message_id": "ask",
                "quote": "月报的月初月末按东八区算，别用 UTC。",
                "origin": "member",
                "context": context,
            }
        ],
    }


@pytest.mark.parametrize(
    ("context", "kept"),
    [
        ([{"message_id": "reply", "quote": "按 UTC+8 算月初月末"}], True),
        # The same Turn's reply supports the value even when the model cites nothing.
        ([], True),
        ([{"message_id": "reply", "quote": "不在原文里的 UTC+8"}], True),
    ],
)
def test_same_turn_agent_reply_witnesses_a_normalized_value(context, kept):
    member = row("ask", "user", "月报的月初月末按东八区算，别用 UTC。", role_id="lin")
    reply = row("reply", "assistant", "report.ts 切月份时按 UTC+8 算月初月末，不再用 UTC。")
    drafts = extract_episode(
        writer := Writer(_timezone_decision(context)), {"id": "e"}, [member, reply]
    )["drafts"]
    assert bool(drafts) is kept
    if kept:
        (draft,) = drafts
        # The Agent's wording supports the value; only the member's words authorize it.
        assert draft["authorizing_evidence_refs"] == draft["source_refs"]
        assert draft["source_refs"][0]["message_id"] == "ask"
        assert draft["context_refs"] == []
    assert writer.calls


def test_extraction_prompt_splits_only_independent_matters_and_keeps_reports(decision_instructions):
    from memos.project_memory.extract import decision

    prompt = decision_instructions
    assert ("Split only independent matters") in prompt
    assert "independently changeable" not in decision.prompt({})
    assert "能各自改动" not in decision.prompt({})
    assert "Exclude plans such as" in prompt


@pytest.mark.parametrize(
    ("validation", "witnessed"),
    [("12 passed in 0.8s", True), ("all 40 tests passed", False)],
    ids=["in-tool-output", "invented"],
)
def test_experience_validation_is_witnessed_by_the_whole_episode(validation, witnessed):
    output = _experience_output()
    output["drafts"][0]["card"]["validation"] = validation
    result = extract_episode(Writer(output), {"id": "episode"}, _experience_rows())
    if witnessed:
        assert result["drafts"][0]["card"]["validation_witnessed"] is True
    else:
        assert not result["drafts"]
        assert result["draft_notes"][0]["reason"] == "validation_unwitnessed"


def test_example_value_from_the_same_turn_reply_keeps_the_decision():
    """v3 t_ledger_loc: the member names the rule, the Agent gives the example file name."""
    member = row("ask", "user", "月报结果写到 reports 目录下，按月份命名。", role_id="lin")
    reply = row("reply", "assistant", "月报结果写到 reports/ 下，文件名按月份，比如 2026-10.txt。")
    output = {
        "episode_summary": "月报输出位置",
        "drafts": [
            {
                "kind": "decision",
                "content": "月报结果写到 reports 目录下，文件名按月份命名，例如 2026-10.txt。",
                "message_id": "ask",
                "quote": "月报结果写到 reports 目录下，按月份命名。",
                "origin": "member",
                "agent_citations": [
                    {"message_id": "reply", "quote": "文件名按月份，比如 2026-10.txt"}
                ],
            }
        ],
    }
    (draft,) = extract_episode(Writer(output), {"id": "e"}, [member, reply])["drafts"]
    # A later example is not part of the member's original naming requirement.
    assert draft["content"] == member["content"]
    assert not draft["agent_citations"]
    assert draft["source_refs"][0]["message_id"] == "ask"


def test_file_name_in_source_path_falls_back_to_the_message_body():
    """v3 t_ledger_tz: the model wrote the file the reply is about as source_path."""
    member = row("ask", "user", "月报的月初月末按东八区算，别用 UTC。", role_id="lin")
    reply = row("reply", "assistant", "report.ts 切月份时按 UTC+8 算月初月末，不再用 UTC。")
    output = {
        "episode_summary": "月报时区",
        "drafts": [
            {
                "kind": "timeline",
                "content": "report.ts 切月份时已改为按 UTC+8 计算月初月末。",
                "message_id": "reply",
                "quote": "report.ts 切月份时按 UTC+8 算月初月末，不再用 UTC。",
                "origin": "delegated",
                "source_path": "/content/report.ts",
            }
        ],
    }
    (draft,) = extract_episode(Writer(output), {"id": "e"}, [member, reply])["drafts"]
    assert draft["source_refs"][0]["source_path"] == "/content"


def test_dropped_drafts_say_why():
    member = row("ask", "user", "导出价格表。", role_id="lin")
    output = {
        "episode_summary": "导出",
        "drafts": [
            {"kind": "decision", "content": "导出价格表", "message_id": "ask", "quote": "不在原文"},
            {
                "kind": "decision",
                "content": "导出价格表",
                "message_id": "gone",
                "quote": "导出价格表",
            },
        ],
    }
    writer = Writer(output)
    result = extract_episode(writer, {"id": "e"}, [member])
    assert result["drafts"] == []
    assert result["episode_summary"] == ""
    assert len(writer.inputs("episode.extract.decision")) == 3
    assert [note["reason"] for note in result["draft_notes"]] == [
        "quote_not_found",
        "message_not_in_episode",
    ]


@pytest.mark.parametrize(
    ("invalid", "reason", "message_id"),
    [
        (
            {"kind": "decision", "content": "导出价格表", "message_id": "ask", "quote": "不在原文"},
            "quote_not_found",
            "ask",
        ),
        ({"kind": "decision", "quote": "导出价格表"}, "invalid_draft_structure", None),
    ],
)
def test_retries_all_invalid_drafts_with_feedback(invalid, reason, message_id):
    member = row("ask", "user", "导出价格表。")
    draft = {"kind": "decision", "content": "导出价格表", "message_id": "ask"}
    writer = Writer(
        {"episode_summary": "导出价格表", "drafts": [invalid]},
        {"episode_summary": "", "drafts": []},
        {"episode_summary": "导出价格表", "drafts": [{**draft, "quote": "导出价格表"}]},
    )

    result = extract_episode(writer, {"id": "e"}, [member])

    assert result["episode_summary"] == "导出价格表"
    assert [item["content"] for item in result["drafts"]] == ["导出价格表"]
    assert len(writer.inputs("episode.extract.decision")) == 3
    assert writer.inputs("episode.extract.decision")[1]["validation_errors"]["drafts"] == [
        {"reason": reason, "message_id": message_id}
    ]


def test_empty_extraction_without_validation_errors_is_skipped():
    writer = Writer({"episode_summary": "", "drafts": []})

    result = extract_episode(writer, {"id": "e"}, [row("ask", "user", "请重复刚才的话。")])

    assert result["extract_status"] == "skipped"
    assert result["episode_summary"] == ""
    assert len({scope for scope, _ in writer.calls}) == len(writer.calls)  # each kind once


def test_extraction_prompt_states_the_v3_review_rules(decision_instructions):
    """Restatements, rules about memory itself and execution steps are not decisions; an
    Agent describing delivered behaviour with “会” reports a result, a wait is a plan."""
    prompt = decision_instructions
    english = (
        "restatements",
        "memory storage",
        "execution steps",
        "unsupported values",
        "old and new values together",
        "relative paths",
    )
    for phrase in (
        *english,
        "descriptions of existing behavior",
        "preserve paths, filenames and formats",
        "wait for the dry-run report",
        "agent_citations",
    ):
        assert phrase in prompt


def _with_attachment(text, status="done"):
    return row(
        "ask",
        "user",
        "按附件里的规范做。",
        role_id="alice",
        attachments=[
            {
                "part_index": 1,
                "type": "file",
                "filename": "spec.md",
                "status": status,
                "text": text,
            },  # fmt: skip
        ],
    )


def test_parsed_attachment_text_is_extraction_input_and_a_citable_source():
    member = _with_attachment("# 规范\n接口超时统一为 30 秒。")
    output = {
        "episode_summary": "按附件规范统一接口超时",
        "drafts": [
            {
                "kind": "timeline",
                "content": "接口超时统一为 30 秒。",
                "message_id": "ask",
                "quote": "接口超时统一为 30 秒。",
                "source_path": "/attachments/0/text",
            }
        ],
    }
    writer = Writer(output)
    result = extract_episode(writer, {"id": "episode"}, [member])
    (sent,) = writer.inputs("episode.extract.experience")[0]["episode"]
    assert sent["attachments"] == [
        {
            "source_path": "/attachments/0/text",
            "name": "spec.md",
            "text": "# 规范\n接口超时统一为 30 秒。",
        },  # fmt: skip
    ]
    assert any("/attachments/<i>/text" in prompt for prompt in writer.prompts)
    (draft,) = result["drafts"]
    assert draft["source_refs"] == [
        {"message_id": "ask", "source_path": "/attachments/0/text", "start": 5, "end": 18}
    ]


def test_unparsed_attachments_are_not_sent_and_long_ones_are_trimmed_first():
    pending = _with_attachment("not yet", status="pending")
    writer = Writer({"episode_summary": "", "drafts": []})
    extract_episode(writer, {"id": "episode"}, [pending])
    assert "attachments" not in writer.inputs("episode.extract.experience")[0]["episode"][0]

    long = _with_attachment("段落。" * 3000)
    reply = row("reply", "assistant", "收到，按规范改。")
    writer = Writer({"episode_summary": "", "drafts": []})
    result = extract_episode(writer, {"id": "episode"}, [long, reply], input_budget=1000)
    member, agent = writer.inputs("episode.extract.experience")[0]["episode"]
    assert len(member["attachments"][0]["text"]) < 3000
    assert agent["content"] == "收到，按规范改。"  # the attachment gave way before the reply
    assert member["content"] == "按附件里的规范做。"
    assert "ask" in result["input_truncations"]


def test_a_long_episode_is_windowed_and_the_previous_window_passes_carry():
    body = "x" * 200
    messages = [row(f"m{i}", "user", body, role_id="alice", turn_id=f"t{i}") for i in range(1, 6)]
    first = {
        "episode_summary": "先按 x 做",
        "drafts": [
            {"kind": "decision", "content": "先按 X 做", "message_id": "m1", "quote": body[:40]}
        ],
        "carry": {"unresolved": ["是否采用 x"]},
    }
    second = {
        "episode_summary": "先按 x 做，再看后续",
        "drafts": [
            {"kind": "decision", "content": "再看后续", "message_id": "m5", "quote": body[:40]}
        ],
    }
    writer = Writer(first, second)

    result = extract_episode(writer, {"id": "episode"}, messages, input_budget=400)

    summaries = writer.inputs("episode.summary")
    assert summaries[0]["window"] == {"index": 1, "total": 2}
    assert summaries[1]["window"]["carry"] == {"unresolved": ["是否采用 x"]}
    assert summaries[1]["running_summary"] == "先按 x 做"
    assert [d["source_refs"][0]["message_id"] for d in result["drafts"]] == ["m1", "m5"]
    assert result["episode_summary"] == "先按 x 做，再看后续"
    assert result["windows_done"] == 2
    assert result["carry"] == {"unresolved": ["是否采用 x"]}


def test_four_messages_split_between_turns_before_trimming_and_resume_with_carry():
    messages = [
        row(str(i), role, "正文" * 90, turn_id=f"t{i // 2}", message_seq=i)
        for i, role in enumerate(["user", "assistant"] * 2)
    ]
    writer = Writer({"episode_summary": "正文", "carry": {"unresolved": ["正文"]}, "drafts": []})
    states = []
    result = extract_episode(
        writer, {"id": "e"}, messages, input_budget=300, on_window=states.append
    )
    summaries = writer.inputs("episode.summary")
    assert [[r["id"] for r in s["episode"]] for s in summaries] == [["0", "1"], ["2", "3"]]
    assert not result["input_truncations"]
    checkpoint = next(s for s in states if s["windows_done"] == 1)
    resumed = Writer({"episode_summary": "正文", "drafts": []})
    extract_episode(resumed, {"id": "e"}, messages, input_budget=300, checkpoint=checkpoint)
    assert resumed.inputs("episode.summary") == [summaries[1]]
    assert summaries[1]["window"]["carry"] == {"unresolved": ["正文"]}


def test_an_episode_without_messages_has_no_window():
    from unittest.mock import Mock

    writer = Mock()
    result = extract_episode(writer, {"id": "episode"}, [])

    assert not writer.write.called
    assert (result["windows_done"], result["carry"]) == (0, None)


def test_extraction_windows_keep_a_multiple_user_request_intact():
    text = "x" * 170
    messages = [
        row("request", "user", text, turn_id="request"),
        row("follow", "user", text, turn_id="request"),
        row("result", "assistant", "Done.", turn_id="request"),
        row("first", "user", text, turn_id="first", chat_time="2026-11-19T08:00:00+08:00"),
        row("last", "user", "Thanks.", turn_id="last"),
    ]
    previous = row("earlier", "user", "An earlier task.", turn_id="earlier")
    writer = Writer({"episode_summary": "", "drafts": []})

    extract_episode(
        writer,
        {"id": "episode", "previous": {"episode_summary": "Earlier summary."}},
        messages,
        [previous],
        input_budget=300,
    )

    first, second = writer.inputs("episode.extract.decision")  # one call per window
    assert [row["id"] for row in first["episode"]] == ["first"]
    assert [row["id"] for row in second["episode"]] == ["request", "follow", "result", "last"]
    assert first["previous_summary"] == "Earlier summary."
    assert [row["id"] for row in first["prior"]] == ["earlier"]
    assert not second["prior"]
    assert "previous_summary" not in second


def test_the_extraction_prompts_explain_every_card_field_and_render_their_limits(
    decision_instructions,
):
    from memos.project_memory.add_limits import LIMITS

    prompt = decision_instructions
    for name in (
        "task",
        "problem",
        "apply_conditions",
        "failed_attempt",
        "apply_steps",
        "why",
        "validation",
        "signal",
        "status",
    ):
        assert f"- {name}（" in prompt, name
    for value in ("test、build、review", "才用 user", "固定为 verified", "failed_attempt"):
        assert value in prompt
    assert f"content 最多 {LIMITS.experience} 字" in prompt
    assert f"Content limit for timeline is {LIMITS.timeline} units" in prompt
    assert f"Limit content to {LIMITS.decision} words" in prompt


class BarrierWriter(Writer):
    """The summary and every kind wait on one barrier: they must be in flight together."""

    def __init__(self, output, *retries, barrier=None, delays=None):
        super().__init__(output, *retries)
        self.barrier = barrier
        self.delays = delays or {}

    def write(self, scope, prompt, inputs):
        import time

        time.sleep(self.delays.get(scope, 0))
        if self.barrier is not None and scope != "episode.review.experience":
            self.barrier.wait(timeout=2)
        return super().write(scope, prompt, inputs)


def _three_drafts():
    return {
        "episode_summary": "导出改成 CSV。",
        "drafts": [
            {
                "kind": "decision",
                "content": "导出用 CSV",
                "message_id": "m1",
                "quote": "导出用 CSV",
            },
            {
                "admission_basis": "type:feedback｜feedback_id:m1｜action_id:m2｜success_id:m2｜reason:导出测试通过",
                "kind": "experience",
                "content": "先跑测试再提交",
                "message_id": "m2",
                "quote": "先跑测试再提交",
                "card": {
                    "task": "提交前检查",
                    "problem": "没跑测试就提交",
                    "apply_steps": "1. 先跑测试",
                    "validation": "导出测试通过",
                    "signal": "test",
                    "status": "verified",
                },
            },
            {
                "kind": "timeline",
                "content": "已完成导出",
                "message_id": "m2",
                "quote": "已完成导出",
            },
        ],
    }


def test_the_window_kinds_and_summary_run_concurrently():
    import threading

    writer = BarrierWriter(
        _three_drafts(),
        barrier=threading.Barrier(4, timeout=2),
    )

    result = extract_episode(
        writer,
        {"id": "episode"},
        [
            row("m1", "user", "导出用 CSV"),
            row("m2", "assistant", "先跑测试再提交，导出测试通过，已完成导出"),
        ],
    )

    assert writer.calls[-1][0] == "episode.review.experience"
    assert {kind for kind, _ in writer.calls[:-1]} == {
        "episode.summary",
        "episode.extract.decision",
        "episode.extract.experience",
        "episode.extract.timeline",
    }
    assert result["windows_done"] == 1


def test_window_drafts_keep_kind_order_when_calls_finish_out_of_order():
    writer = BarrierWriter(
        _three_drafts(),
        delays={
            "episode.extract.timeline": 0.05,
            "episode.extract.experience": 0.02,
        },
    )

    result = extract_episode(
        writer,
        {"id": "episode"},
        [
            row("m1", "user", "导出用 CSV"),
            row("m2", "assistant", "先跑测试再提交，导出测试通过，已完成导出"),
        ],
    )

    assert [draft["kind"] for draft in result["drafts"]] == [
        "decision",
        "experience",
        "timeline",
    ]


def test_a_failed_kind_keeps_the_other_kinds_checkpointed():
    class FailingWriter(Writer):
        def write(self, scope, prompt, inputs):
            if scope == "episode.extract.timeline":
                raise ModelError("timeline unavailable")
            return super().write(scope, prompt, inputs)

    states = []
    writer = FailingWriter(_three_drafts())

    with pytest.raises(ModelError, match="timeline unavailable"):
        extract_episode(
            writer,
            {"id": "episode"},
            [
                row("m1", "user", "导出用 CSV"),
                row("m2", "assistant", "先跑测试再提交，导出测试通过，已完成导出"),
            ],
            on_window=states.append,
        )

    window = states[-1]["window"]
    assert window["kinds"] == ["decision", "experience"]
    assert [draft["kind"] for draft in window["drafts"]] == ["decision", "experience"]


def test_a_resumed_window_reasks_only_the_unfinished_kinds():
    writer = Writer(_three_drafts())
    checkpoint = {
        "windows_done": 0,
        "window": {
            "index": 1,
            "drafts": [
                {
                    "kind": "decision",
                    "draft_id": "kept",
                    "content": "导出用 CSV",
                    "source_refs": [{"message_id": "m1", "source_path": "/content"}],
                }
            ],
            "notes": [],
            "dropped": 0,
            "summary": "",
            "carry": None,
            "kinds": ["decision"],
            "summary_done": False,
        },
    }

    result = extract_episode(
        writer,
        {"id": "episode"},
        [
            row("m1", "user", "导出用 CSV"),
            row("m2", "assistant", "先跑测试再提交，导出测试通过，已完成导出"),
        ],
        checkpoint=checkpoint,
    )

    assert writer.inputs("episode.extract.decision") == []
    assert len(writer.inputs("episode.extract.experience")) == 1
    assert len(writer.inputs("episode.extract.timeline")) == 1
    assert len(writer.inputs("episode.summary")) == 1
    assert any(draft.get("draft_id") == "kept" for draft in result["drafts"])


def test_an_empty_summary_is_repaired_only_when_the_window_drafted():
    drafted = Writer(
        {
            "episode_summary": "",
            "drafts": [
                {
                    "kind": "decision",
                    "content": "导出用 CSV",
                    "message_id": "m1",
                    "quote": "导出用 CSV",
                }
            ],
        },
        {"episode_summary": "导出改成 CSV。", "drafts": []},
    )
    result = extract_episode(
        drafted,
        {"id": "episode"},
        [row("m1", "user", "导出用 CSV"), row("m2", "assistant", "先跑测试再提交，已完成导出")],
    )
    assert len(drafted.inputs("episode.summary")) == 2
    assert result["episode_summary"] == "导出改成 CSV。"

    quiet = Writer({"episode_summary": "", "drafts": []})
    extract_episode(
        quiet,
        {"id": "episode"},
        [row("m1", "user", "导出用 CSV"), row("m2", "assistant", "先跑测试再提交，已完成导出")],
    )
    assert len(quiet.inputs("episode.summary")) == 1


@pytest.mark.parametrize(
    ("scope", "field", "feedback"),
    [
        ("episode.summary", "episode_summary", "summary"),
        ("episode.extract.decision", "drafts", "schema"),
    ],
)
def test_extraction_retries_only_the_lane_that_returned_an_invalid_schema(scope, field, feedback):
    statement = "The team agreed to cap the connection pool at 16."
    valid = {
        "episode_summary": statement,
        "drafts": [
            {"kind": "decision", "content": statement, "message_id": "msg", "quote": statement}
        ],
    }

    class SchemaRepairWriter(Writer):
        def _answer(self, current_scope, index):
            output = super()._answer(current_scope, index)
            if current_scope == scope and index == 0:
                output.pop(field)
            return output

    writer = SchemaRepairWriter(valid)
    result = extract_episode(
        writer, {"id": "episode"}, [row("msg", "user", statement)], entry_types=["decision"]
    )
    assert result["episode_summary"] == statement
    assert len(result["drafts"]) == 1
    first, repaired = writer.inputs(scope)
    assert "validation_errors" not in first
    assert feedback in repaired["validation_errors"]
    other = "episode.extract.decision" if scope == "episode.summary" else "episode.summary"
    assert len(writer.inputs(other)) == 1


class GateJudge(Writer):
    """A Writer whose judge answers the S2 admission scopes through `decide`."""

    def __init__(self, output, decide):
        super().__init__(output)
        self.decide = decide
        self.asked = []

    def judge(self, scope, state, questions):
        self.asked.append((scope, state, questions))
        return self.decide(scope, state, questions)


@pytest.mark.parametrize("body", ["Hi", "你好！", "", "Review this"])
def test_chatter_cannot_hide_a_readable_attachment(body):
    fact = "CSV export shipped."
    text = "# Release notes\n" + fact
    member = _with_attachment(text)
    member["content"] = body
    member["attachments"].insert(0, {"status": "failed", "text": "unreadable"})
    draft = {
        "kind": "timeline",
        "message_id": "ask",
        "quote": fact,
        "content": fact,
        "source_path": "/attachments/1/text",
    }
    hub = GateJudge(
        {"drafts": [draft], "episode_summary": fact},
        lambda scope, state, questions: {key: Answer(key, "yes") for key in questions},
    )
    result = extract_episode(hub, {"id": "ep"}, [member])
    assert len(hub.calls) == 4
    for _, inputs in hub.calls:
        assert inputs["episode"][0]["attachments"] == [
            {"source_path": "/attachments/1/text", "name": "spec.md", "text": text}
        ]
    assert not hub.asked
    (verified,) = result["drafts"]
    (ref,) = verified["source_refs"]
    assert ref["source_path"] == "/attachments/1/text"
    assert text[ref["start"] : ref["end"]] == fact


@pytest.mark.parametrize(
    "attachments",
    [[], [{"status": "failed", "text": "error"}], [{"status": "done", "text": "  \n"}]],
)
def test_greetings_without_readable_evidence_are_free(attachments):
    hub = GateJudge({}, lambda *args: {})
    messages = [row("u", "user", "Hi", attachments=attachments), row("a", "assistant", "你好！")]
    result = extract_episode(hub, {"id": "ep"}, messages)
    assert result["windows_done"] == 0
    assert not hub.calls and not hub.asked


@pytest.mark.parametrize("with_result", [False, True])
def test_greetings_do_not_hide_tool_activity(with_result):
    messages = [row("u", "user", "Hi"), _tool_explanation("a", "收到")]
    if with_result:
        messages.append(row("t", "tool", "Export finished."))
    hub = GateJudge(
        {"episode_summary": "", "drafts": []}, lambda *args: {"chatter": Answer("chatter", "yes")}
    )
    extract_episode(hub, {"id": "ep"}, messages)
    (summary,) = hub.inputs("episode.summary")
    assert summary["episode"][1]["tools"] == ["check"]
    assert "private-arg" not in str(hub.calls)
    if with_result:
        assert summary["episode"][2]["content"] == "Export finished."


def test_attachment_protects_only_its_own_window_from_chatter():
    member = _with_attachment("Release notes. " * 60)
    member["content"] = "Hi"
    other = row("bye", "user", "Thanks!", turn_id="next")
    hub = GateJudge(
        {"episode_summary": "", "drafts": []},
        lambda *args: {"chatter": Answer("chatter", "yes")},
    )
    result = extract_episode(hub, {"id": "ep"}, [member, other], input_budget=350)
    assert result["windows_done"] == 2
    assert [state["messages"] for _, state, _ in hub.asked] == [
        [{"role": "user", "content": "Thanks!"}]
    ]
    (summary,) = hub.inputs("episode.summary")
    assert summary["episode"][0]["attachments"][0]["text"].startswith("Release notes.")


def test_a_chatter_window_costs_one_judge_call_and_no_extraction():
    body = "x" * 200
    messages = [
        row("first", "user", "先按 X 做。" + body, turn_id="t1"),
        row("reply", "assistant", "好。" + body, turn_id="t1"),
        row("thanks", "user", "谢谢，收到。" + body, turn_id="t2"),
        row("welcome", "assistant", "不客气。" + body, turn_id="t2"),
        row("bye", "user", "就这样。" + body, turn_id="t2"),
    ]
    output = {
        "episode_summary": "先按 X 做",
        "drafts": [
            {
                "kind": "decision",
                "content": "先按 X 做",
                "message_id": "first",
                "quote": "先按 X 做",
            }
        ],
    }

    def decide(scope, state, questions):
        if scope != "episode.chatter":
            return {}
        chatter = any(
            "谢谢" in item["content"] or "就这样" in item["content"] for item in state["messages"]
        )
        return {"chatter": Answer("chatter", "yes" if chatter else "no")}

    judge = GateJudge(output, decide)
    result = extract_episode(judge, {"id": "e"}, messages, input_budget=400)

    asked = [
        (state, questions) for scope, state, questions in judge.asked if scope == "episode.chatter"
    ]
    assert [len(state["messages"]) for state, _ in asked] == [2, 3]
    assert [list(questions) for _, questions in asked] == [["chatter"], ["chatter"]]
    # Only the substantive window pays for a summary and the kinds.
    assert [inputs["window"]["index"] for inputs in judge.inputs("episode.summary")] == [1]
    assert [inputs["window"]["index"] for inputs in judge.inputs("episode.extract.decision")] == [1]
    assert result["windows_done"] == 2
    assert result["episode_summary"] == "先按 X 做"


@pytest.mark.parametrize("text", ["我想用 CSV 导出。", "导出要怎么做呢？"])
def test_empty_decision_extraction_is_final(text):
    hub = GateJudge({"episode_summary": "导出", "drafts": []}, lambda *_: {})
    result = extract_episode(hub, {"id": "e"}, [row("ask", "user", text)], entry_types=["decision"])
    assert not result["drafts"]
    assert len(hub.inputs("episode.extract.decision")) == 1
    assert all(scope == "episode.chatter" for scope, *_ in hub.asked)


@pytest.mark.parametrize("value", ["30 seconds", "30000ms", "3.5%"])
def test_space_decision_keeps_numbers_outside_the_final_quote(value):
    first = row("m1", "user", f"All APIs use {value}.", turn_id="t1")
    final = row(
        "m2",
        "user",
        "支付 API 超时时间改为 60 秒。",
        turn_id="t2",
        chat_time="2026-11-19T09:01:00+08:00",
    )
    content = f"Payment APIs use 60 seconds. Other APIs keep {value}."
    group = {
        "kind": "decision",
        "message_id": "m2",
        "rules": [
            {
                "content": content,
                "quote": final["content"],
                "context": [{"message_id": "m1", "quote": first["content"]}],
            }
        ],
    }

    judge = GateJudge({"episode_summary": "API timeouts", "drafts": [group]}, lambda *_: {})
    result = extract_episode(judge, {"id": "e"}, [first, final], entry_types=["decision"])
    (draft,) = result["drafts"]
    assert draft["content"] == content
    assert draft["quote"] == final["content"]
    assert all(scope != "episode.content.witnessed.decision" for scope, *_ in judge.asked)
    assert all(scope == "episode.chatter" for scope, *_ in judge.asked)
    assert draft["supporting_sources"][0]["quote"] == first["content"]


@pytest.mark.parametrize("identifier", ["PG17", "src/cache.py"])
def test_space_decision_still_checks_identifiers(identifier):
    quote = "Set the timeout to 30 seconds."
    item = {
        "kind": "decision",
        "message_id": "m",
        "quote": quote,
        "content": f"Set the {identifier} timeout to 30 seconds.",
    }
    writer = Writer({"episode_summary": quote, "drafts": [item]})
    result = extract_episode(writer, {"id": "e"}, [row("m", "user", quote)])
    assert result["drafts"][0]["content"] == quote
    assert result["draft_notes"][0]["unwitnessed"] == [identifier]


def test_a_conclusion_the_member_did_not_authorize_is_dropped():
    # The member asks for an unrelated cleanup; the conclusion only appears in the Agent reply.
    member = row(
        "ask", "user", "探针相关的删除吧，然后原来的两个目录移动到对的地方。", role_id="alice"
    )
    output = {
        "episode_summary": "清理探针和目录",
        "drafts": [
            {
                "kind": "decision",
                "content": "QUANT-6 汇总父 issue 保持在 backlog 状态，不自动唤醒",
                "message_id": "ask",
                "quote": "探针相关的删除吧，然后原来的两个目录移动到对的地方。",
            }
        ],
    }

    output["drafts"][0]["origin"] = "adopted"
    result = extract_episode(Writer(output), {"id": "e"}, [member])
    assert not result["drafts"]
    assert "adoption_without_proposal" in {n["reason"] for n in result["draft_notes"]}


def test_timeline_input_excludes_tool_messages():
    member = row("ask", "user", "把导出改成 CSV。", role_id="alice")
    tool = row("run", "tool", "extract/episode.py: _MAX_WORKERS = 4")
    output = {
        "episode_summary": "导出改成 CSV",
        "drafts": [
            {
                "kind": "timeline",
                "content": "导出改为 CSV",
                "message_id": "ask",
                "quote": "把导出改成 CSV。",
            }
        ],
    }

    writer = Writer(output)
    extract_episode(writer, {"id": "e"}, [member, tool])

    (inputs,) = writer.inputs("episode.extract.timeline")
    assert [message["role"] for message in inputs["episode"]] == ["user"]


def test_a_read_only_observation_is_not_a_timeline():
    member = row("ask", "user", "看看现在的实现。", role_id="alice")
    reply = row("say", "assistant", "已有代码有一套失败重试机制。")
    hub = GateJudge({"episode_summary": "阅读实现", "drafts": []}, lambda *_: {})
    result = extract_episode(hub, {"id": "e"}, [member, reply], entry_types=["timeline"])
    assert not result["drafts"] and len(hub.inputs("episode.extract.timeline")) == 1
    assert all(scope == "episode.chatter" for scope, *_ in hub.asked)


_TRIAL = "type:trial｜subproblem:导出超时｜failure_count:3｜failure_ids:f1,f2,f3｜success_id:run｜reason:修复后测试通过"
_FEEDBACK = "type:feedback｜feedback_id:ask｜action_id:fix｜success_id:run｜reason:调整后通过测试"


def _experience_output():
    return {
        "episode_summary": "导出超时排查",
        "drafts": [
            {
                "admission_basis": _FEEDBACK,
                "kind": "experience",
                "content": "导出超时先查连接池上限",
                "message_id": "fix",
                "quote": "连接池上限调到 16 后不再超时",
                "origin": "delegated",
                "card": {
                    "task": "排查导出超时",
                    "problem": "连接池上限不足",
                    "apply_steps": "先查连接池上限",
                    "status": "verified",
                    "validation": "12 passed in 0.8s",
                    "signal": "test",
                },
            }
        ],
    }


def _experience_rows():
    return [
        row("ask", "user", "导出偶尔超时，先查连接池再改", role_id="alice"),
        row("fix", "assistant", "连接池上限调到 16 后不再超时"),
        row("run", "tool", "pytest tests/export ... 12 passed in 0.8s"),
    ]


def _trial_rows():
    ask, fix, run = _experience_rows()
    return [
        ask,
        row("f1", "tool", "重启后仍超时"),
        row("f2", "tool", "调整队列后仍超时"),
        row("f3", "tool", "改为分批后仍超时"),
        fix,
        run,
    ]


@pytest.mark.parametrize(
    "basis",
    [
        None,
        {},
        "",
        "type:trial",
        _TRIAL.replace("subproblem:导出超时｜", ""),
        _TRIAL.replace("导出超时", " "),
        _TRIAL.replace("type:trial｜subproblem:导出超时", "subproblem:导出超时｜type:trial"),
        _TRIAL.replace("f1,f2,f3", "f2,f1,f3"),
        _TRIAL.replace("success_id:run", "success_id:f3"),
        _TRIAL.replace("success_id:run", "success_id:f2"),
        _FEEDBACK.replace("action_id:fix", "action_id:f1"),
        _FEEDBACK.replace("success_id:run", "success_id:f1"),
        _TRIAL.replace("trial", "other"),
        _TRIAL.replace("｜", "|"),
        _TRIAL.replace("reason:", "type:"),
        _TRIAL.split("reason:")[0] + "reason:  ",
        _TRIAL + "\nmore",
        _TRIAL.replace("count:3", "count:2").replace(",f3", ""),
        _TRIAL.replace("count:3", "count:3.0"),
        _TRIAL.replace("count:3", "count:4"),
        _TRIAL.replace("f2,f3", "f2,f2"),
        _TRIAL.replace("f3", "previous"),
        _TRIAL.replace("run", "previous"),
        _FEEDBACK.replace("ask", "fix"),
        _FEEDBACK.replace("ask", "previous"),
        _FEEDBACK.replace("fix", "previous"),
        _FEEDBACK.replace("run", "previous"),
        _FEEDBACK.replace("action_id:fix｜", ""),
    ],
)
def test_invalid_admission_is_filtered_without_retry(basis):
    output = _experience_output()
    draft = output["drafts"][0]
    if basis is None:
        draft.pop("admission_basis", None)
    else:
        draft["admission_basis"] = basis
    writer = Writer(output)
    result = extract_episode(
        writer,
        {"id": "e"},
        _trial_rows(),
        [row("previous", "user", "上一个 Episode")],
        entry_types={"experience"},
    )
    assert not result["drafts"]
    assert result["dropped_drafts"] == 1
    assert result["draft_notes"][0]["reason"].startswith("admission_")
    assert len(writer.inputs("episode.extract.experience")) == 1


@pytest.mark.parametrize(
    ("basis", "role"), [(_TRIAL, "user"), (_FEEDBACK, "user"), (_FEEDBACK, "member")]
)
def test_admission_evidence_is_checked_but_not_stored(basis, role):
    output = _experience_output()
    output["drafts"][0]["admission_basis"] = basis + ": OK"
    messages = _trial_rows() if basis == _TRIAL else _experience_rows()
    messages[0]["role"] = role
    result = extract_episode(Writer(output), {"id": "e"}, messages, entry_types={"experience"})
    (draft,) = result["drafts"]
    assert "admission_basis" not in draft and "admission_basis" not in draft["card"]
    assert result["dropped_drafts"] == 0


def test_admission_keeps_qualifying_siblings_without_retry():
    output = _experience_output()
    draft = output["drafts"][0]
    output["drafts"] = [
        {**draft, "admission_basis": _TRIAL.replace("count:3", "count:2").replace(",f3", "")},
        {**draft, "admission_basis": _TRIAL.replace("count:3", "count:4").replace("f3", "f3,f4")},
    ]
    messages = _trial_rows()
    messages.insert(-2, row("f4", "tool", "延长等待时间后仍超时"))
    writer = Writer(output)
    result = extract_episode(writer, {"id": "e"}, messages, entry_types={"experience"})
    assert len(result["drafts"]) == result["dropped_drafts"] == 1
    assert result["draft_notes"][0]["reason"] == "admission_insufficient_failures"
    assert len(writer.inputs("episode.extract.experience")) == 1


@pytest.mark.parametrize("non_tool", ["ask", "fix"])
def test_trial_rejects_non_tool_failure_even_with_three_tool_results(non_tool):
    output = _experience_output()
    draft = output["drafts"][0]
    ids = "ask,f1,f2,f3" if non_tool == "ask" else "f1,f2,f3,fix"
    mixed = _TRIAL.replace("count:3", "count:4").replace("f1,f2,f3", ids)
    output["drafts"] = [
        {**draft, "admission_basis": mixed},
        {**draft, "admission_basis": _TRIAL},
    ]
    writer = Writer(output)
    result = extract_episode(writer, {"id": "e"}, _trial_rows(), entry_types={"experience"})
    assert len(result["drafts"]) == result["dropped_drafts"] == 1
    assert result["draft_notes"][0]["reason"] == "admission_invalid_failure_role"
    assert len(writer.inputs("episode.extract.experience")) == 1


def test_admission_failure_is_excluded_from_other_retry_feedback():
    output = _experience_output()
    draft = output["drafts"][0]
    initial = {
        **output,
        "drafts": [
            {**draft, "admission_basis": _FEEDBACK.replace("ask", "fix")},
            {**draft, "quote": "不在原文里的引文"},
        ],
    }
    writer = Writer(initial, output)
    result = extract_episode(writer, {"id": "e"}, _experience_rows(), entry_types={"experience"})
    _, retry = writer.inputs("episode.extract.experience")
    assert retry["validation_errors"]["drafts"] == [
        {"reason": "quote_not_found", "message_id": "fix"}
    ]
    assert len(result["drafts"]) == result["dropped_drafts"] == 1
    assert result["draft_notes"][0]["reason"].startswith("admission_")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("task", None),
        ("problem", "  "),
        ("apply_steps", ["step"]),
        ("validation", "  "),
        ("signal", "none"),
        ("signal", "tool"),
        ("signal", ["test"]),
        ("signal", None),
        ("status", "candidate"),
        ("status", "failed_attempt"),
        ("status", None),
        ("validation", "unsupported result"),
    ],
)
def test_invalid_experience_is_filtered_before_reuse_check(field, value):
    output = _experience_output()
    card = output["drafts"][0]["card"]
    if value is None:
        del card[field]
    else:
        card[field] = value
    hub = GateJudge(output, lambda *_: {})
    result = extract_episode(hub, {"id": "e"}, _experience_rows(), entry_types={"experience"})
    assert not result["drafts"]
    assert result["dropped_drafts"] == 1
    assert result["draft_notes"][0]["kind"] == "experience"
    reason = "validation_unwitnessed" if value == "unsupported result" else f"invalid_{field}"
    if value == "candidate":
        reason = "admission_invalid_format"
    assert result["draft_notes"][0]["reason"] == reason
    assert not hub.inputs("episode.review.experience")


def test_verified_experience_filter_keeps_other_drafts_in_the_batch():
    output = _experience_output()
    output["drafts"].append(
        {
            "kind": "decision",
            "message_id": "ask",
            "quote": "先查连接池再改",
            "content": "先查连接池再改",
        }
    )
    invalid = _experience_output()["drafts"][0]
    invalid["content"] = "另一项建议"
    invalid["card"]["status"] = "candidate"
    output["drafts"].append(invalid)
    hub = GateJudge(output, lambda *_: {})
    result = extract_episode(hub, {"id": "e"}, _experience_rows())
    assert sorted(d["kind"] for d in result["drafts"]) == ["decision", "experience"]
    assert result["dropped_drafts"] == 1
    (batch,) = hub.inputs("episode.review.experience")
    assert len(batch["drafts"]) == 1
    assert batch["drafts"][0]["card"]["status"] == "verified"


@pytest.mark.parametrize("answer", ["yes", "unsure", "no"])
def test_experience_review_keeps_the_verified_card_unless_rejected(answer):
    def review(inputs):
        result = review_reply(inputs)
        result["reviews"][0]["has_reuse_value"] = answer
        return result

    hub = Writer(_experience_output())
    hub.review = review
    result = extract_episode(hub, {"id": "e"}, _experience_rows())
    if answer == "no":
        assert not result["drafts"]
        assert result["draft_notes"][0]["reason"] == "experience_review_has_reuse_value"
    else:
        assert [draft["content"] for draft in result["drafts"]] == ["导出超时先查连接池上限"]
        assert result["drafts"][0]["card"]["status"] == "verified"


def test_timeline_prompt_separates_milestones_and_requires_reported_evidence():
    from memos.project_memory.extract import timeline

    prompt = timeline.prompt({"timeline_limit": "73"})
    assert "timeline is 73 units" in prompt
    assert "results explicitly reported in this window" in prompt
    assert "a later merge counts separately" in prompt
    assert "Tool names cannot prove completion" in prompt
    assert "primary source of validation" not in prompt
    assert "Never expand a partial pause" in prompt


def test_short_confirmation_with_prior_proposal_is_not_chatter():
    hub = GateJudge(
        {"drafts": [], "episode_summary": "ok"}, lambda *_: {"chatter": Answer("chatter", "yes")}
    )
    extract_episode(
        hub,
        {"id": "e"},
        [row("yes", "user", "同意。")],
        previous_messages=[row("proposal", "assistant", "建议改为 60 秒。")],
    )
    assert not hub.asked and hub.inputs("episode.extract.decision")


@pytest.mark.parametrize("supported", [True, False])
def test_experience_why_and_failed_attempt_with_later_success_in_one_window(supported):
    reason = "导出器在内存里保留了全部订单"
    failure = "一次加载全部订单时内存耗尽"
    quote = f"{failure}。改为分批导出。"
    messages = [
        row("ask", "user", "修复订单导出", role_id="alice"),
        row("fix", "assistant", quote + (reason if supported else "")),
        row("test", "tool", "导出测试通过"),
    ]
    card = {
        "task": "导出订单",
        "problem": "内存耗尽",
        "failed_attempt": failure,
        "apply_steps": "1. 分批导出。",
        "why": reason,
        "signal": "test",
        "status": "verified",
        "validation": "导出测试通过",
    }
    raw = {
        "admission_basis": "type:feedback｜feedback_id:ask｜action_id:fix｜success_id:test｜reason:分批导出通过测试",
        "kind": "experience",
        "content": "分批导出",
        "quote": quote,
        "message_id": "fix",
        "reason_quote": failure,
        "card": card,
    }
    hub = Writer({"drafts": [raw], "episode_summary": "导出订单"})

    def review(inputs):
        result = review_reply(inputs)
        result["reviews"][0]["why_check"] = "yes" if supported else "no"
        return result

    hub.review = review
    (draft,) = extract_episode(hub, {"id": "e"}, messages, entry_types={"experience"})["drafts"]
    assert "reason_quote" not in draft
    assert draft["card"]["why"] == (reason if supported else None)
    assert draft["card"]["failed_attempt"] == failure
    assert draft["card"]["status"] == "verified"
    assert draft["card"]["validation_witnessed"] is True


@pytest.mark.parametrize("verdict", ["yes", "no", "unsure"])
def test_why_uses_only_verified_context_in_the_experience_review(verdict):
    cause = "慢查询长期占用池中连接"
    output = _experience_output()
    raw = output["drafts"][0]
    raw["context"] = [{"message_id": "ask", "quote": cause}]
    raw["card"]["why"] = "慢查询使可用连接不足"
    rows = _experience_rows()
    rows[0]["content"] += "。" + cause + "。"

    def review(inputs):
        (item,) = inputs["drafts"]
        assert item["context"] == [cause]
        assert item["quote"] == raw["quote"]
        assert item["card"]["why"] == raw["card"]["why"]
        result = review_reply(inputs)
        result["reviews"][0]["why_check"] = verdict
        return result

    hub = Writer(output)
    hub.review = review
    (draft,) = extract_episode(hub, {"id": "e"}, rows, entry_types={"experience"})["drafts"]
    assert draft["card"]["why"] == (raw["card"]["why"] if verdict == "yes" else None)
    assert len(hub.inputs("episode.review.experience")) == 1


def test_shortened_experience_quotes_restore_only_the_main_quote():
    output = _experience_output()
    draft = output["drafts"][0]
    draft["quote"] = "检查 [a]+ …[省略]… (完成)."
    short = "run [ok] …[省略]… 12 passed"
    draft["card"].update(validation=short, status="verified")
    messages = _experience_rows()
    messages[1]["content"] = "前缀检查 [a]+\n" + "甲" * 2000 + "\n(完成).后缀"
    messages[2]["content"] = "run [ok]\n" + "a" * 2000 + "\n12 passed"
    hub = GateJudge(output, lambda *_: {})
    result = extract_episode(
        hub, {"id": "e"}, messages, input_budget=350, entry_types={"experience"}
    )
    (saved,) = result["drafts"]
    assert saved["quote"] == messages[1]["content"][2:-2]
    ref = saved["source_refs"][0]
    assert messages[1]["content"][ref["start"] : ref["end"]] == saved["quote"]
    assert saved["card"]["validation"] == short
    assert saved["card"]["validation_witnessed"]
    assert not any(
        scope.startswith(("episode.quote", "episode.experience.validation"))
        for scope, *_ in hub.asked
    )


def test_extraction_reviews_long_experience_without_chatter():
    output = _experience_output()
    output["drafts"][0]["context"] = [{"message_id": "ask", "quote": "先查连接池"}]
    messages = _experience_rows()
    messages[1]["content"] += "x" * 900
    hub = GateJudge(output, lambda *_: {})
    extract_episode(hub, {"id": "e"}, messages, entry_types={"experience"})
    (batch,) = hub.inputs("episode.review.experience")
    (item,) = batch["drafts"]
    assert batch["episode"][1]["content"] == messages[1]["content"]
    assert item["context"] == ["先查连接池"]
    assert item["quote"] == output["drafts"][0]["quote"]
    (question,) = hub.prompts_for("episode.review.experience")
    assert "信号错误" in question and "不重判准入或重算失败次数" in question
    assert "无法判断卡片是否可复用时，答 unsure" in question


@pytest.mark.parametrize("role", ["tool", "assistant", "user"])
def test_user_confirmation_requires_member_source(role):
    output = _experience_output()
    output["drafts"][0]["card"].update(
        signal="user", validation="我确认修复有效", status="verified"
    )
    output["drafts"][0]["admission_basis"] = _FEEDBACK.replace(
        "success_id:run", "success_id:confirmation"
    )
    messages = [*_experience_rows(), row("confirmation", role, "我确认修复有效")]
    hub = GateJudge(output, lambda *_: {})
    result = extract_episode(hub, {"id": "e"}, messages, entry_types={"experience"})
    if role == "user":
        assert result["drafts"][0]["card"]["validation_witnessed"] is True
    else:
        assert not result["drafts"]
        assert result["draft_notes"][0]["reason"] == "validation_unwitnessed"
    assert not any(s == "episode.experience.validation" for s, *_ in hub.asked)


def test_omission_match_requires_one_pair_in_a_single_clipped_field():
    from memos.project_memory.add_evidence import omitted_spans

    quote = "a+ …[省略]… c?"
    assert omitted_spans("xa+\n.b\nc?y", quote) == [(1, 9)]
    for text in ("a+ b c? c?", "a+ a+ b c?", "aaa b c?", "c? b a+"):
        assert len(omitted_spans(text, quote)) != 1
    assert not omitted_spans("a+b c?", "…[省略]… c?")
    assert not omitted_spans("a+b c?", "a+ …[省略]…")


def test_validation_does_not_join_messages_and_uses_only_selected_clipped_source():
    from memos.project_memory.extract.common import _witness_validations

    ms = [
        row("l", "tool", "left"),
        row("r", "tool", "right"),
        row("a", "tool", "start 1 end"),
        row("b", "tool", "start 2 end"),
    ]
    cards = [
        {"kind": "experience", "draft_id": str(i), "card": {"validation": s, "signal": "test"}}
        for i, s in enumerate(["left right", "start …[省略]… end", "start 1 end"])
    ]
    _witness_validations(
        cards,
        ms,
        success_ids={"0": "l", "1": "b", "2": "a"},
        truncated={"a": ["/content"], "b": ["/content"]},
    )
    assert [d["card"]["validation_witnessed"] for d in cards] == [False, True, True]
    _witness_validations(cards, ms, success_ids={"0": "l", "1": "b", "2": "a"}, truncated={})
    assert not cards[1]["card"]["validation_witnessed"]


def test_validation_fallback_uses_late_evidence_and_one_shared_budget():
    from memos.project_memory.extract.common import _witness_validations

    left = "passed test_connection_one"
    right = "passed test_connection_two"
    messages = [
        row("head", "assistant", "early context " + "x" * 8000),
        row("one", "tool", "first result " + left + " " + "y" * 8000),
        row("two", "tool", "second result " + right + " " + "z" * 8000),
    ]
    cards = [
        {
            "kind": "experience",
            "draft_id": str(i),
            "card": {"validation": v, "signal": "test", "apply_steps": "check pool"},
        }
        for i, v in enumerate(
            [left, left + " …[省略]… " + right, "no match", "second result " + right + " extra"]
        )
    ]
    calls = []

    def judge(scope, state, questions):
        calls.append((scope, state, questions))
        return {k: Answer(k, "yes") for k in questions}

    _witness_validations(
        cards, messages, judge, success_ids={"0": "one", "1": "one", "2": "head", "3": "two"}
    )
    (call,) = calls
    assert call[0] == "episode.experience.validation"
    assert set(call[2]) == {"witnessed:1", "witnessed:2", "witnessed:3"}
    snippets = call[1]["episode"]
    assert sum(len(s["text"]) for s in snippets) <= 6000
    text = " ".join(s["text"] for s in snippets)
    assert left in text and right in text and "early context" in text
    assert text.count(right) == 1
    for snippet in snippets:
        assert len(snippet["draft_ids"]) == 1
        if "1" in snippet["draft_ids"]:
            assert right not in snippet["text"] and "early context" not in snippet["text"]
    assert "check pool" in str(call)
    assert all(d["card"]["validation_witnessed"] for d in cards)


def test_validation_context_preserves_distant_hits_in_one_tool_result():
    from memos.project_memory.extract.soft import _validation_context

    left, right = "run integration suite", "integration suite passed"
    sources = [("a", "tool", left + "x" * 12000 + right)]
    excerpts = _validation_context({"d": {"validation": f"{left} …[省略]… {right}!"}}, sources)
    text = " ".join(item["text"] for item in excerpts)
    assert left in text and right in text
    assert len(text) <= 6001


def _tool_explanation(mid, content, role="assistant", **kwargs):
    return row(
        mid,
        role,
        content,
        tool_calls=[{"function": {"name": "check", "arguments": '{"value":"private-arg"}'}}],
        **kwargs,
    )


def _window_size(inputs):
    return len(
        json.dumps([inputs["prior"], inputs["episode"]], ensure_ascii=False, separators=(",", ":"))
    )


def test_experience_budget_protects_only_tool_explanations_and_reuses_retry_input():
    messages = [
        row("u", "user", "检查导出"),
        _tool_explanation("a", "a" * 300),
        _tool_explanation("b", "b" * 1000, role="agent"),
        row("c", "assistant", "c" * 1000),
        row("d", "tool", "d" * 1000),
    ]
    hub = Writer({"episode_summary": ""}, {"drafts": []})
    extract_episode(
        hub, {}, messages, input_budget=510, entry_types={"experience", "decision", "timeline"}
    )
    base = hub.inputs("episode.summary")[0]
    ordinary = Writer({"episode_summary": "", "drafts": []})
    extract_episode(ordinary, {}, messages, input_budget=510, entry_types={"decision", "timeline"})
    for scope in ("episode.summary", "episode.extract.decision", "episode.extract.timeline"):
        assert hub.inputs(scope)[0]["episode"] == ordinary.inputs(scope)[0]["episode"]
    exp, retry = hub.inputs("episode.extract.experience")
    assert exp["episode"] == retry["episode"]
    assert [r["id"] for r in exp["episode"]] == ["u", "a", "b", "c", "d"]
    assert exp["episode"][1]["content"] == "a" * 300
    protected = exp["episode"][2]["content"]
    assert 511 <= len(protected) <= 512 and protected.count("…[省略]…") == 1
    assert 0 < len(base["episode"][1]["content"]) < 300
    assert exp["episode"][3:] == base["episode"][3:]
    assert exp["episode"][1] is not base["episode"][1]
    assert "private-arg" not in json.dumps(exp)
    assert messages[2]["content"] == "b" * 1000


def test_experience_budget_counts_escaped_increment_latest_first_per_window():
    from memos.project_memory.add_extraction import _shorten

    body = 'a"\\\n' * 300
    messages = [
        m
        for i in ("1", "2", "3")
        for m in (
            row(i, "user", "检查", turn_id=i),
            _tool_explanation(i + "a", body, turn_id=i),
            _tool_explanation(i + "b", body, turn_id=i),
        )
    ]
    hub = Writer({"episode_summary": "", "drafts": []})
    extract_episode(
        hub, {}, messages, input_budget=300, experience_extra_budget=40, entry_types={"experience"}
    )
    bases = hub.inputs("episode.summary")
    assert len(bases) == 3
    for base, exp in zip(bases, hub.inputs("episode.extract.experience"), strict=True):
        base_text = base["episode"][-1]["content"]
        size_limit = len(json.dumps(base_text, ensure_ascii=False)) + 80
        expected = max(
            (
                text
                for limit in range(len(base_text), 513)
                if len(json.dumps(text := _shorten(body, limit), ensure_ascii=False)) <= size_limit
            ),
            key=len,
        )
        assert exp["episode"][-1]["content"] == expected
        assert 76 <= _window_size(exp) - _window_size(base) <= 80
        assert exp["episode"][-1]["content"].count("…[省略]…") == 1


def test_experience_budget_preserves_longer_base_and_does_not_restore_removed_rows():
    hub = Writer({"drafts": [], "episode_summary": ""})
    extract_episode(hub, {}, [_tool_explanation("one", "x" * 2000)], input_budget=400)
    (base,) = hub.inputs("episode.summary")
    assert len(base["episode"][0]["content"]) > 512
    assert hub.inputs("episode.extract.experience")[0]["episode"] == base["episode"]
    hub = Writer({"drafts": [], "episode_summary": ""})
    extract_episode(
        hub, {}, [_tool_explanation(str(i), "x" * 300) for i in range(5)], input_budget=150
    )
    assert [r["id"] for r in hub.inputs("episode.extract.experience")[0]["episode"]] == ["4"]


def test_clipped_tool_activity_bypasses_chatter():
    hub = GateJudge(
        {"episode_summary": "tool output", "drafts": []},
        lambda *_: {"chatter": Answer("chatter", "yes")},
    )
    extract_episode(
        hub,
        {"id": "e"},
        [_tool_explanation("a", "a" * 1000), row("b", "user", "b" * 500)],
        input_budget=250,
    )
    assert not hub.asked and hub.inputs("episode.extract.experience")


@pytest.mark.parametrize("length", [200, 1500])
@pytest.mark.parametrize("budget", [330, 390])
def test_experience_budget_checkpoint_uses_actual_clipped_sources(length, budget):
    output = _experience_output()
    text = "start " + "x" * length + " end"
    short = "start …[省略]… end"
    messages = [
        _experience_rows()[0],
        _tool_explanation("fix", text, attachments=[{"status": "done", "text": "z" * 1000}]),
        row("tail", "assistant", "y" * 1000),
    ]
    item = output["drafts"][0]
    item["admission_basis"] = _FEEDBACK.replace("success_id:run", "success_id:fix")
    item["quote"] = text if length == 200 else short
    item["card"]["validation"] = short
    states = []
    hub = Writer(output)
    result = extract_episode(
        hub,
        {"id": "e"},
        messages,
        input_budget=budget,
        entry_types={"experience"},
        on_window=states.append,
    )
    if length > 512:
        (draft,) = result["drafts"]
        assert draft["quote"] == text
        assert draft["card"]["validation_witnessed"] is True
    else:
        assert not result["drafts"]
        assert result["draft_notes"][0]["reason"] == "validation_unwitnessed"
    assert "fix" in states[-1]["input_truncations"]
    paths = states[-1]["experience_truncations"].get("fix", [])
    # At 330 the upstream clipper drops the attachment. At 390 it keeps an excerpt.
    assert ("/attachments/0/text" in paths) is (budget == 390)
    assert ("/content" in paths) is (length > 512)
    resume = Writer(output)
    restored = extract_episode(
        resume,
        {"id": "e"},
        messages,
        input_budget=budget,
        entry_types={"experience"},
        checkpoint=states[-1],
    )
    assert [scope for scope, _ in resume.calls] == (
        ["episode.review.experience"] if result["drafts"] else []
    )
    assert restored["drafts"] == result["drafts"]
    assert restored["dropped_drafts"] == result["dropped_drafts"]


@pytest.mark.parametrize("case", ["empty", "call", "same_call", "same_output", "attachment"])
def test_trial_counts_executions_not_similar_text(case):
    output = _experience_output()
    output["drafts"][0]["admission_basis"] = _TRIAL
    rows = _trial_rows()
    for i in range(1, 4):
        rows[i].update(tool_call_id=str(i), content="timeout")
    if case == "empty":
        rows[2]["content"] = " "
    elif case == "call":
        rows[2].update(
            role="assistant", content="", tool_calls=[{"id": "t", "function": {"name": "test"}}]
        )
    elif case == "same_call":
        rows[2]["tool_call_id"] = "1"
    elif case == "attachment":
        rows[2].update(content="", attachments=[{"status": "done", "text": "timeout"}])
    hub = Writer(output)
    result = extract_episode(hub, {"id": "e"}, rows, entry_types={"experience"})
    assert bool(result["drafts"]) == (case in {"same_output", "attachment"})
    assert len(hub.inputs("episode.extract.experience")) == 1


@pytest.mark.parametrize("signal", ["user", "test"])
def test_success_id_cannot_borrow_a_validation_from_another_message(signal):
    output = _experience_output()
    output["drafts"][0]["card"]["signal"] = signal
    rows = _experience_rows()
    rows[0]["content"] += " 12 passed in 0.8s"
    if signal == "test":
        rows[-1]["content"] = "still failing"
    hub = GateJudge(output, lambda *_: {})
    result = extract_episode(hub, {"id": "e"}, rows, entry_types={"experience"})
    assert not result["drafts"]
    reviews = [state for scope, state, _ in hub.asked if scope == "episode.experience.validation"]
    assert len(reviews) == (signal == "test")
    if reviews:
        assert "still failing" in str(reviews) and "12 passed" not in str(reviews)


@pytest.mark.parametrize(
    "invalid", ["feedback", "action", "mismatch", "old_success", "old_quote", None]
)
def test_feedback_across_late_uploaded_turns_requires_each_context(invalid):
    ask, fix, run = _experience_rows()
    ask.update(turn_id="early")
    fix.update(turn_id="early")
    run.update(turn_id="late", chat_time="2026-11-19T09:10:00+08:00")
    later = row(
        "continue", "user", "继续验证" + "x" * 640, turn_id="late", chat_time=run["chat_time"]
    )
    output = _experience_output()
    d = output["drafts"][0]
    refs = [{"message_id": m["message_id"], "quote": m["content"]} for m in (ask, fix)]
    d.update(message_id="run", quote=run["content"], context=refs)
    if invalid == "feedback":
        refs.pop(0)
    elif invalid == "action":
        refs.pop()
    elif invalid == "mismatch":
        refs[1]["quote"] = "错误引文"
    elif invalid == "old_success":
        d["admission_basis"] = _FEEDBACK.replace("success_id:run", "success_id:fix")
        d["card"]["validation"] = fix["content"]
    elif invalid == "old_quote":
        d.update(message_id="fix", quote=fix["content"])
    hub = Writer({"episode_summary": "导出超时", "drafts": [], "carry": str(refs)}, output)
    out = extract_episode(
        hub, {"id": "e"}, [later, run, ask, fix], entry_types={"experience"}, input_budget=250
    )
    assert out["windows_done"] == 2
    assert len(hub.inputs("episode.extract.experience")) == 2
    if invalid:
        assert not out["drafts"] and out["draft_notes"][0]["reason"].startswith("admission_")
    else:
        assert [ref["message_id"] for ref in out["drafts"][0]["context_refs"]] == ["ask", "fix"]


def test_success_binding_survives_partial_and_complete_window_resume():
    states = []
    messages = _experience_rows()
    result = extract_episode(
        Writer(_experience_output()),
        {"id": "e"},
        messages,
        entry_types={"experience"},
        on_window=states.append,
    )
    (draft,) = result["drafts"]
    assert "success_id" not in json.dumps(result)
    for state in (next(s for s in states if s["window"]["drafts"]), states[-1]):
        assert state["experience_success_ids"] == {draft["draft_id"]: "run"}
        resumed = extract_episode(
            Writer(_experience_output()),
            {"id": "e"},
            messages,
            entry_types={"experience"},
            checkpoint=json.loads(json.dumps(state)),
        )
        assert resumed["drafts"] == result["drafts"]


@pytest.mark.parametrize("include_report", [False, True])
def test_late_trial_counts_earlier_failures_without_context_and_uses_success_attachment(
    include_report,
):
    ask, first, second, third, fix, run = _trial_rows()
    report = row("report", "assistant", "调整队列后仍超时")
    first["content"] += "x" * 600
    later = row("next", "user", "继续复验")
    for message in (later, third, fix, run):
        message.update(turn_id="next", chat_time="2026-11-19T09:10:00+08:00")
    run.update(content="", attachments=[{"status": "done", "text": "12 passed in 0.8s"}])
    output = _experience_output()
    basis = _TRIAL
    carry = "role=tool f1 重启、f2 调整队列仍超时"
    if include_report:
        basis = basis.replace("count:3", "count:4").replace("f2,f3", "f2,report,f3")
        carry += "，report 转述超时"
    output["drafts"][0]["admission_basis"] = basis
    writer = Writer({"episode_summary": "导出超时", "carry": carry, "drafts": []}, output)
    result = extract_episode(
        writer,
        {"id": "e"},
        [later, third, fix, run, ask, first, second, report],
        entry_types={"experience"},
        input_budget=285,
    )
    assert result["windows_done"] == 2
    assert len(writer.inputs("episode.extract.experience")) == 2
    if include_report:
        assert not result["drafts"]
        assert result["dropped_drafts"] == 1
        assert result["draft_notes"][0]["reason"] == "admission_invalid_failure_role"
        return
    (draft,) = result["drafts"]
    assert draft["context_refs"] == []
    assert draft["card"]["validation_witnessed"] is True


def _correction():
    quote = "只比总数会漏检，请逐个比较编号的出现次数。"
    return {
        "kind": "experience",
        "origin": "member",
        "message_id": "ask",
        "quote": quote,
        "content": "核对导入时逐个比较编号的出现次数。",
        "admission_basis": "type:feedback｜feedback_id:ask｜reply_id:reply｜reason:成员纠正后仅收到回复",
        "card": {
            "task": "核对导入",
            "problem": "只比总数会漏检",
            "apply_conditions": "编号允许重复",
            "apply_steps": "逐个比较编号的出现次数。",
            "validation": None,
            "signal": "none",
            "status": "candidate",
        },
    }


@pytest.mark.parametrize("member,agent", [("user", "assistant"), ("member", "agent")])
def test_candidate_binds_reply_without_claiming_success(member, agent):
    draft = _correction()
    draft["card"]["validation_witnessed"] = True
    writer = Writer({"episode_summary": "纠正核对方法", "drafts": [draft]})
    messages = [row("ask", member, draft["quote"]), row("reply", agent, "明白了。")]
    result = extract_episode(writer, {"id": "e"}, messages)
    (stored,) = result["drafts"]
    assert stored["card"] == {**draft["card"], "why": None, "validation_witnessed": False}
    assert stored["origin"] == "member"
    assert not {"reply_id", "feedback_id", "success_id", "admission_basis"} & stored.keys()
    (sent,) = writer.inputs("episode.review.experience")[0]["drafts"]
    assert sent["reply_id"] == "reply" and "success_id" not in sent
    assert sent["message_id"] == "ask" and sent["quote"] == draft["quote"]


def _assert_candidate_rejected(draft, messages):
    writer = Writer({"episode_summary": "核对", "drafts": [draft]})
    result = extract_episode(writer, {"id": "e"}, messages, entry_types={"experience"})
    assert not result["drafts"]
    assert not writer.inputs("episode.review.experience")


@pytest.mark.parametrize(
    "before,after",
    [
        ([], []),
        ([], [row("reply", "assistant", " ", tool_calls=[{"function": {"name": "check"}}])]),
        ([], [row("reply", "tool", "明白了。")]),
        ([], [row("reply", "assistant", "明白了。", turn_id="other")]),
        ([row("reply", "assistant", "明白了。")], []),
    ],
    ids=["absent", "tool-call-only", "wrong-role", "other-turn", "before-feedback"],
)
def test_candidate_needs_later_reply_in_same_turn(before, after):
    draft = _correction()
    messages = [*before, row("ask", "user", draft["quote"]), *after]
    _assert_candidate_rejected(draft, messages)


@pytest.mark.parametrize(
    "fields,card",
    [
        ({"origin": None}, {}),
        ({"message_id": "reply", "quote": "明白了。"}, {}),
        ({"admission_basis": "type:feedback｜reply_id:reply｜feedback_id:ask｜reason:仅回复"}, {}),
        ({}, {"validation": "明白了。"}),
        ({}, {"signal": "user"}),
        ({}, {"apply_steps": " "}),
        ({}, {"status": "verified", "validation": "明白了。", "signal": "review"}),
    ],
)
def test_invalid_candidate_never_reaches_review(fields, card):
    draft = {**_correction(), **fields}
    draft["card"].update(card)
    _assert_candidate_rejected(
        draft, [row("ask", "user", _correction()["quote"]), row("reply", "assistant", "明白了。")]
    )


def test_candidate_requires_explicit_null_validation():
    draft = _correction()
    del draft["card"]["validation"]
    _assert_candidate_rejected(
        draft, [row("ask", "user", draft["quote"]), row("reply", "assistant", "明白了。")]
    )


def test_trial_cannot_be_downgraded_to_candidate():
    draft = _correction()
    draft["admission_basis"] = _TRIAL
    messages = _trial_rows()
    messages[0]["content"] = draft["quote"]
    _assert_candidate_rejected(draft, messages)


@pytest.mark.parametrize("change", [None, "problem", "apply_conditions", "apply_steps", "rejected"])
def test_later_verified_feedback_supersedes_only_matching_reviewed_candidate(change):
    candidate = _correction()
    verified = {
        **candidate,
        "admission_basis": "type:feedback｜feedback_id:ask｜action_id:fix｜success_id:run｜reason:已核对",
        "message_id": "fix",
        "quote": "逐个比较编号的出现次数。",
        "origin": "delegated",
        "context": [{"message_id": "ask", "quote": candidate["quote"]}],
        "card": {
            **candidate["card"],
            "status": "verified",
            "validation": "核对通过",
            "signal": "test",
        },
    }
    if change and change != "rejected":
        verified["card"][change] += "另查缺失编号。"
    later = {"turn_id": "later", "chat_time": "2026-11-19T09:10:00+08:00"}
    messages = [
        row("ask", "user", candidate["quote"]),
        row("reply", "assistant", "明白。" + " " * 600),
        row("go", "user", "开始核对", **later),
        row("fix", "assistant", verified["quote"], **later),
        row("run", "tool", "核对通过", **later),
    ]
    writer = Writer(
        {"episode_summary": "成员纠正", "drafts": [candidate]},
        {"episode_summary": "执行通过", "drafts": [verified]},
    )

    def review(inputs):
        output = review_reply(inputs)
        for sent, verdict in zip(inputs["drafts"], output["reviews"], strict=True):
            if change == "rejected" and "success_id" in sent:
                verdict["facts_supported"] = "no"
        return output

    writer.review = review
    saved = []
    options = {"input_budget": 285, "entry_types": {"experience"}}
    result = extract_episode(writer, {"id": "e"}, messages, on_window=saved.append, **options)
    assert result["windows_done"] == 2
    assert sum(len(batch["drafts"]) for batch in writer.inputs("episode.review.experience")) == 2
    expected = {"verified", "candidate"}
    if change is None:
        expected.remove("candidate")
    elif change == "rejected":
        expected.remove("verified")
    assert {d["card"]["status"] for d in result["drafts"]} == expected
    assert result["dropped_drafts"] == 2 - len(expected)
    resumed = extract_episode(writer, {"id": "e"}, messages, checkpoint=saved[-1], **options)
    assert resumed["drafts"] == result["drafts"]


def test_candidate_keeps_member_evidence_when_reply_has_an_agent_note():
    draft = {**_correction(), "note": "n1"}
    messages = [
        row("ask", "user", draft["quote"]),
        row("reply", "assistant", "明白。<experience_note>以后注意核对。</experience_note>"),
    ]
    hub = Writer({"episode_summary": "核对导入", "drafts": [draft]})
    (stored,) = extract_episode(hub, {"id": "e"}, messages)["drafts"]
    assert "experience_note" not in stored
    assert "signal" not in stored and stored["card"]["signal"] == "none"
