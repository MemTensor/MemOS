"""S2 reviews only the experience drafts, once all windows have supplied evidence."""

import json

import pytest

from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.extract import experience, experience_review
from memos.project_memory.judge import LLMBackend, ModelError
from tests.project_memory.helpers import review_reply
from tests.project_memory.test_add_extraction import Writer, _correction, row


SCOPE = "episode.review.experience"


def _draft(mid, text, steps):
    return {
        "kind": "experience",
        "message_id": mid,
        "quote": text,
        "content": text,
        "admission_basis": f"type:feedback｜feedback_id:q｜action_id:{mid}｜success_id:t｜reason:重试成功",
        "card": {
            "task": "检查导出",
            "problem": "导出失败",
            "apply_steps": steps,
            "signal": "test",
            "validation": "分批重试成功。",
            "status": "verified",
        },
    }


def _messages():
    return [
        row("q", "user", "导出失败如何排查？"),
        row(
            "a",
            "assistant",
            "检查响应头。",
            tool_calls=[{"function": {"name": "inspect", "arguments": "not-for-review"}}],
        ),
        row("b", "assistant", "查看导出记录。"),
        row("t", "tool", "分批重试成功。"),
    ]


class ReviewHub(Writer):
    def __init__(self, drafts, change=None):
        super().__init__({"episode_summary": "检查导出", "drafts": drafts})
        self.change = change

    def write(self, scope, prompt, inputs):
        if scope != SCOPE:
            return super().write(scope, prompt, inputs)
        self.calls.append((scope, inputs))
        self.prompts.append(prompt)
        reviews = review_reply(inputs)["reviews"]
        if self.change:
            self.change(reviews)
        return {"reviews": list(reversed(reviews))}


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_bilingual_review_schema(lang):
    prompt = experience_review.prompt(lang)
    schema, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"reviews"') :])
    for term in (
        "success_id",
        "why_check",
        "evidence_gaps",
        "unsupported",
        "contradicted",
        "unsafe",
        "unsure",
        "tool_calls[].function.arguments",
    ):
        assert term in prompt
    (example,) = schema["reviews"]
    assert example.pop("draft_id")
    assert example == {
        "has_reuse_value": "yes",
        "facts_supported": "yes",
        "independently_executable": "yes",
        "scope_consistent": "yes",
        "why_check": "yes",
        "step_checks": [{"step": 1, "status": "supported"}],
    }


def test_review_receives_the_complete_percentage_formula():
    formula = "Compute the percentage as count / total * 100."
    draft = _draft("a", formula, "1. Count rows.\n2. " + formula)
    draft["card"]["validation"] = "Percentage check passed."
    hub = ReviewHub([draft])
    messages = [
        row("q", "user", "Calculate the percentage."),
        row("a", "assistant", formula),
        row("t", "tool", "Percentage check passed."),
    ]
    result = extract_episode(hub, {"id": "ep"}, messages, entry_types=["experience"])
    (sent,) = hub.inputs(SCOPE)
    assert sent["drafts"][0]["steps"] == ["Count rows.", formula]
    assert sent["drafts"][0]["quote"] == formula
    assert result["drafts"][0]["quote"] == formula


def test_one_batch_only_after_validation_filters_by_id_and_preserves_other_kinds():
    good = _draft("a", "检查响应头。", "1. 检查响应头。\n2. 分批重试。")
    bad = _draft("b", "查看导出记录。", "1. 查看导出记录。\n2. 清空队列。")
    decision = {
        "kind": "decision",
        "message_id": "d",
        "content": "使用分批导出",
        "quote": "使用分批导出",
    }

    def change(reviews):
        reviews[1]["step_checks"][1] = {"step": 2, "status": "unsafe"}

    hub = ReviewHub([good, bad, decision], change)
    out = extract_episode(
        hub,
        {"id": "ep"},
        [row("d", "user", "使用分批导出"), *_messages()],
        previous_messages=[row("old", "user", "not-for-review")],
    )
    (sent,) = hub.inputs(SCOPE)
    assert len(sent["drafts"]) == 2
    assert sent["drafts"][0]["card"]["validation_witnessed"] is True
    assert sent["drafts"][0]["steps"] == ["检查响应头", "分批重试"]
    assert sent["episode"][-1]["role"] == "tool"
    assert "not-for-review" not in json.dumps(sent)
    assert [d["kind"] for d in out["drafts"]] == ["decision", "experience"]
    assert out["drafts"][1]["card"]["apply_steps"] == good["card"]["apply_steps"]
    assert out["dropped_drafts"] == 1
    (note,) = out["draft_notes"]
    assert note["reason"] == "experience_review_unsafe"
    assert note["message_id"] == "b" and note["step"] == 2


@pytest.mark.parametrize(
    "key", ["has_reuse_value", "facts_supported", "scope_consistent", "independently_executable"]
)
def test_negative_check_overrides_model_approval_without_reextracting(key):
    hub = ReviewHub(
        [_draft("a", "检查响应头。", "检查响应头")],
        lambda reviews: reviews[0].update({key: "no", "verdict": "pass"}),
    )
    result = extract_episode(hub, {"id": "ep"}, _messages(), entry_types=["experience"])
    assert result["drafts"] == [] and result["extract_status"] == "skipped"
    assert result["draft_notes"][0]["reason"] == "experience_review_" + key
    assert len(hub.inputs(experience.SCOPE)) == len(hub.inputs(SCOPE)) == 1


@pytest.mark.parametrize(
    "change",
    [
        {"status": "contradicted"},
        {"status": "unsupported"},
        {"status": "unsafe"},
    ],
)
def test_a_negative_step_still_rejects_the_draft(change):
    hub = ReviewHub(
        [_draft("a", "检查响应头。", "1. 检查响应头。\n2. 清空队列。")],
        lambda reviews: reviews[0]["step_checks"][1].update(change),
    )
    result = extract_episode(hub, {"id": "ep"}, _messages(), entry_types=["experience"])
    assert not result["drafts"]
    assert result["draft_notes"][0]["step"] == 2


@pytest.mark.parametrize(
    "change",
    [
        lambda rows: rows.clear(),
        lambda rows: rows.append(rows[0]),
        lambda rows: rows[0].update(draft_id="unknown"),
        lambda rows: rows[0].update(facts_supported="false"),
        lambda rows: rows[0].update(facts_supported=True),
        lambda rows: rows[0]["step_checks"][0].update(step=True),
        lambda rows: rows[0].update(step_checks=[]),
        lambda rows: rows[0]["step_checks"][0].update(status="unknown"),
        lambda rows: rows[0]["step_checks"][0].update(step=2),
    ],
)
def test_invalid_review_is_retryable_and_reuses_window_checkpoint(change):
    hub = ReviewHub([_draft("a", "检查响应头。", "检查响应头")], change)
    saved = []
    with pytest.raises(ModelError):
        extract_episode(hub, {"id": "ep"}, _messages(), on_window=saved.append)
    hub.change = None
    result = extract_episode(hub, {"id": "ep"}, _messages(), checkpoint=saved[-1])
    assert len(result["drafts"]) == 1
    assert len(hub.inputs(SCOPE)) == 2 and len(hub.inputs(experience.SCOPE)) == 1


def test_skip_review_when_no_surviving_experience():
    hub = ReviewHub([_draft("a", "不存在", "检查响应头")])
    result = extract_episode(hub, {"id": "ep"}, _messages())
    assert not result["drafts"] and not hub.inputs(SCOPE)


@pytest.mark.parametrize("actions", ["   ", None, " ".join(f"{i}. do it" for i in range(1, 10))])
def test_invalid_steps_never_reach_review(actions):
    hub = ReviewHub([_draft("a", "检查响应头。", actions)])
    result = extract_episode(hub, {"id": "ep"}, _messages(), entry_types=["experience"])
    assert not result["drafts"] and not hub.inputs(SCOPE)
    assert result["draft_notes"][0]["reason"] == (
        "experience_review_invalid_steps" if actions and actions.strip() else "invalid_apply_steps"
    )


def test_review_does_not_lose_a_clipped_source_or_reintroduce_its_full_body():
    from memos.project_memory.extract.experience_review import review_drafts

    quote = "检查响应头。" + "x" * 50000 + "改为分批导出。"
    draft = _draft("a", quote, "检查响应头")
    draft.update(draft_id="first", source_refs=[{"message_id": "a"}])
    hub = ReviewHub([])
    rows = [
        {"id": "a", "role": "assistant", "content": quote},
        {"id": "b", "role": "user", "content": "后续问题" * 300},
    ]
    # In storage content has already been shortened to the per-entry limit.
    draft["content"] = "检查响应头"
    assert review_drafts(
        hub, [draft], rows, [], 300, "zh", reply_ids={}, success_ids={"first": "a"}, sources=[]
    ) == [draft]
    (sent,) = hub.inputs(SCOPE)
    assert sent["evidence_gaps"]["a"] == ["/content"]
    assert "x" * 1500 not in json.dumps(sent)


def test_attachment_evidence_and_review_batch_boundaries():
    from memos.project_memory.extract.experience_review import review_drafts

    drafts = []
    for i in range(4):
        draft = _draft("a", "Check headers", "\n".join(f"{n}. Check headers" for n in range(1, 9)))
        draft.update(draft_id=str(i), source_refs=[{"message_id": "a"}])
        drafts.append(draft)
    hub = ReviewHub([])
    rows = [
        {
            "id": "a",
            "role": "user",
            "content": "Checklist",
            "attachments": [{"text": "Check headers", "source_path": "/attachments/0/text"}],
        }
    ]
    assert (
        review_drafts(
            hub,
            drafts,
            rows,
            [],
            12000,
            "en",
            reply_ids={},
            success_ids={str(i): "a" for i in range(4)},
            sources=[],
        )
        == drafts
    )
    assert [len(batch["drafts"]) for batch in hub.inputs(SCOPE)] == [3, 1]
    assert all(p.startswith("[system]") for p in hub.prompts)


@pytest.mark.parametrize("body", ['{"reviews":[],"reviews":[]}', '{"outer":{"reviews":[]}'])
def test_never_rescue_an_ambiguous_or_truncated_judge_reply(body):
    class LLM:
        def generate(self, messages):
            return body

    with pytest.raises(ModelError):
        LLMBackend(LLM(), retries=0).generate(SCOPE, "prompt", None)


def test_experience_steps_preserve_decimal_operands():
    text = "1. Read amount.\n2. Check for nulls.\n3. Use amount / 100.0 as the value."
    assert experience_review.steps(text) == [
        "Read amount.",
        "Check for nulls.",
        "Use amount / 100.0 as the value.",
    ]


def test_experience_steps_keep_numbered_lists_and_versions():
    assert experience_review.steps("1、2 秒后重试；2．检查 3.11.7 版本;3. 设置 0．25 秒超时") == [
        "2 秒后重试",
        "检查 3.11.7 版本",
        "设置 0．25 秒超时",
    ]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("1. Return ratio * 100.", ["Return ratio * 100."]),
        ("1. Return ratio *\n  100.\n2. Check.", ["Return ratio *\n  100.", "Check."]),
        ("1. Return ratio *\n100.", ["Return ratio *\n100."]),
        ("1. Divide by 2.\nCheck for rounding.", ["Divide by 2.\nCheck for rounding."]),
        (
            "Retry on status 503. Keep the original request.",
            ["Retry on status 503. Keep the original request."],
        ),
        ("1. Limit rows to 100.\n2. Use port 8080.", ["Limit rows to 100.", "Use port 8080."]),
        ("1. Divide by 2. 2. Round to 3.", ["Divide by 2.", "Round to 3."]),
        (
            "1. Count rows. 2. Multiply by 100. 3. Check.",
            ["Count rows.", "Multiply by 100.", "Check."],
        ),
        ("1、设置上限 10．；2．重试 3．", ["设置上限 10．", "重试 3．"]),
    ],
)
def test_experience_steps_keep_integers_in_the_action(text, expected):
    assert experience_review.steps(text) == expected


def test_review_gaps_identify_removed_rows_and_attachments_without_leaking_text():
    draft = _draft("a", "检查响应头。", "检查响应头")
    draft.update(draft_id="x", source_refs=[{"message_id": "a"}])
    rows = [
        {
            "id": "a",
            "role": "user",
            "content": "x" * 3000,
            "attachments": [
                {"source_path": "/attachments/1/text", "text": "x" * 900 + "hidden" + "x" * 900}
            ],
        },
        {"id": "t", "role": "tool", "content": "x" * 3000},
    ]
    hub = ReviewHub([])
    experience_review.review_drafts(
        hub, [draft], rows, [], 100, "zh", reply_ids={}, success_ids={"x": "t"}, sources=[]
    )
    (sent,) = hub.inputs(SCOPE)
    assert sent["evidence_gaps"] == {"a": ["/content", "/attachments/1/text"], "t": ["*"]}
    assert "hidden" not in json.dumps(sent)


def test_success_ids_survive_checkpoint_restore_and_unsure_does_not_reject():
    a = _draft("a", "检查响应头。", "检查响应头")
    b = _draft("b", "查看导出记录。", "查看导出记录")
    b["admission_basis"] = b["admission_basis"].replace("success_id:t", "success_id:t2")
    b["card"]["validation"] = "核对通过。"
    messages = [*_messages(), row("t2", "tool", "核对通过。")]

    def unsure(reviews):
        for review in reviews:
            review["step_checks"][0]["status"] = "unsure"
            review["facts_supported"] = "unsure"

    hub = ReviewHub([a, b], lambda reviews: reviews.clear())
    saved = []
    with pytest.raises(ModelError):
        extract_episode(hub, {"id": "ep"}, messages, on_window=saved.append)
    hub.change = unsure
    result = extract_episode(hub, {"id": "ep"}, messages, checkpoint=saved[-1])
    assert len(result["drafts"]) == 2
    for sent in hub.inputs(SCOPE):
        assert {d["message_id"]: d["success_id"] for d in sent["drafts"]} == {"a": "t", "b": "t2"}
    assert all("success_id" not in d and "success_id" not in d["card"] for d in result["drafts"])


@pytest.mark.parametrize("value", [None, True, "unknown"])
def test_why_check_required_when_reason_present(value):
    draft = _draft("a", "检查响应头。", "检查响应头")
    draft["card"]["why"] = "响应头标明限制。"

    def change(reviews):
        if value is None:
            del reviews[0]["why_check"]
        else:
            reviews[0]["why_check"] = value

    with pytest.raises(ModelError):
        extract_episode(ReviewHub([draft], change), {"id": "ep"}, _messages())


def test_checkpoint_includes_review_prompt(monkeypatch):
    hub = ReviewHub([_draft("a", "检查响应头。", "检查响应头")])
    saved = []
    extract_episode(hub, {"id": "ep"}, _messages(), on_window=saved.append)
    original = experience_review.prompt
    monkeypatch.setattr(experience_review, "prompt", lambda lang: original(lang) + " updated")
    extract_episode(hub, {"id": "ep"}, _messages(), checkpoint=saved[-1])
    assert len(hub.inputs(experience.SCOPE)) == 2


def test_unsafe_takes_precedence_over_other_step_and_card_failures():
    def change(reviews):
        (review,) = reviews
        review["facts_supported"] = "no"
        review["step_checks"][0]["status"] = "unsupported"
        review["step_checks"][1]["status"] = "unsafe"

    hub = ReviewHub([_draft("a", "检查响应头。", "1. 重新导出。 2. 清空队列。")], change)
    result = extract_episode(hub, {"id": "ep"}, _messages(), entry_types=["experience"])
    (note,) = result["draft_notes"]
    assert (note["reason"], note["step"]) == ("experience_review_unsafe", 2)


def test_duplicate_verdict_cannot_replace_another_draft():
    drafts = [
        _draft("a", "检查响应头。", "检查响应头"),
        _draft("b", "查看导出记录。", "查看导出记录"),
    ]

    def duplicate(reviews):
        reviews[1]["draft_id"] = reviews[0]["draft_id"]

    with pytest.raises(ModelError, match="duplicate draft id"):
        extract_episode(
            ReviewHub(drafts, duplicate), {"id": "ep"}, _messages(), entry_types=["experience"]
        )


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_candidate_example_and_review_agree(lang):
    prompt = experience.prompt({}, lang)
    start = prompt.rindex('{"drafts": [', 0, prompt.index("reply_id:m22"))
    output, _ = json.JSONDecoder().raw_decode(prompt[start:])
    (draft,) = output["drafts"]
    assert draft["admission_basis"].startswith(
        "type:feedback｜feedback_id:m21｜reply_id:m22｜reason:"
    )
    assert draft["message_id"] == "m21" and draft["origin"] == "member"
    assert draft["card"]["status"] == "candidate"
    assert draft["card"]["validation"] is None and draft["card"]["signal"] == "none"
    for key in ("candidate", "reply_id", "verified", "success_id"):
        assert key in experience_review.prompt(lang)


@pytest.mark.parametrize(
    "feedback,reply",
    [
        ("新增一个导出按钮。", "我会按编号比对。"),
        ("总数不对。", "我建议按编号比对。"),
        ("只查总数会漏检，请按编号比对。", "已按编号比对，执行失败。"),
        ("只查总数会漏检，请按编号比对。", "已经执行，结果还不知道。"),
    ],
)
def test_candidate_review_rejects_unsupported_corrections(feedback, reply):
    draft = {**_correction(), "quote": feedback}
    hub = ReviewHub([draft], lambda reviews: reviews[0].update(facts_supported="no"))
    messages = [row("ask", "user", feedback), row("reply", "assistant", reply)]
    result = extract_episode(hub, {"id": "e"}, messages)
    assert not result["drafts"]
    assert hub.inputs(SCOPE)[0]["drafts"][0]["reply_id"] == "reply"


def test_mixed_review_keeps_candidate_with_evidence_gap_on_resume():
    correction = _correction()
    correction.update(
        message_id="m5", admission_basis="type:feedback｜feedback_id:m5｜reply_id:m6｜reason:仅回复"
    )
    messages = [
        *_messages(),
        row("same", "user", correction["quote"], turn_id="second", message_seq=5),
        row("same", "assistant", "好的" + "。" * 8000, turn_id="second", message_seq=6),
    ]
    verified = _draft("a", "检查响应头。", "检查响应头")
    hub = ReviewHub([verified], lambda reviews: reviews.clear())
    hub.answers = (*hub.answers, {"episode_summary": "核对导入", "drafts": [correction]})
    saved = []
    options = {"input_budget": 1600, "entry_types": {"experience"}}
    with pytest.raises(ModelError):
        extract_episode(hub, {"id": "e"}, messages, on_window=saved.append, **options)

    def unsure(reviews):
        for review in reviews:
            review["facts_supported"] = "unsure"

    hub.change = unsure
    result = extract_episode(hub, {"id": "e"}, messages, checkpoint=saved[-1], **options)
    assert len(result["drafts"]) == 2
    batch = hub.inputs(SCOPE)[-1]
    assert batch["evidence_gaps"]
    sent = {d["message_id"]: d for d in batch["drafts"]}
    assert sent["m5"]["reply_id"] == "m6" and "success_id" not in sent["m5"]
    ref = next(d for d in result["drafts"] if d["card"]["status"] == "candidate")["source_refs"][0]
    assert (ref["message_id"], ref["message_seq"]) == ("same", 5)
    assert sent["a"]["success_id"] == "t" and "reply_id" not in sent["a"]
