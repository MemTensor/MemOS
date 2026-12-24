"""S2 reviews only the experience drafts, once all windows have supplied evidence."""

import json

import pytest

from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.extract import experience, experience_review
from memos.project_memory.judge import LLMBackend, ModelError
from tests.project_memory.test_add_extraction import Writer, row


SCOPE = "episode.review.experience"


def _draft(mid, text, steps):
    return {
        "kind": "experience",
        "message_id": mid,
        "quote": text,
        "content": text,
        "card": {"task": "检查导出", "problem": "导出失败", "apply_steps": steps},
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
        reviews = []
        for item in inputs["drafts"]:
            reviews.append(
                {
                    "draft_id": item["draft_id"],
                    "has_reuse_value": True,
                    "facts_supported": True,
                    "independently_executable": True,
                    "scope_consistent": True,
                    "step_checks": [
                        {"step": i, "status": "supported"} for i, _ in enumerate(item["steps"], 1)
                    ],
                }
            )
        if self.change:
            self.change(reviews)
        return {"reviews": list(reversed(reviews))}


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_no_standalone_lookup_knowledge(lang):
    prompt = experience.prompt({"experience_limit": "100"}, lang)
    assert "保留能省去重复搜索" not in prompt
    assert "save repeated searches" not in prompt
    assert ("项目知识不能单独成卡" if lang == "zh" else "No standalone project knowledge") in prompt


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_step_verdict_only_schema(lang):
    prompt = experience_review.prompt(lang)
    schema, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"reviews"') :])
    assert schema["reviews"][0]["step_checks"] == [{"step": 1, "status": "supported"}]


def test_review_receives_the_complete_percentage_formula():
    formula = "Compute the percentage as count / total * 100."
    draft = _draft("a", formula, "1. Count rows.\n2. " + formula)
    hub = ReviewHub([draft])
    messages = [row("q", "user", "Calculate the percentage."), row("a", "assistant", formula)]
    result = extract_episode(hub, {"id": "ep"}, messages, entry_types=["experience"])
    (sent,) = hub.inputs(SCOPE)
    assert sent["drafts"][0]["steps"] == ["Count rows.", formula]
    assert sent["drafts"][0]["quote"] == formula
    assert result["drafts"][0]["quote"] == formula


def test_one_batch_only_after_validation_filters_by_id_and_preserves_other_kinds():
    good = _draft("a", "检查响应头。", "1. 检查响应头。\n2. 分批重试。")
    good["card"].update(validation="分批重试成功。", signal="test", status="verified")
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
        lambda reviews: reviews[0].update({key: False, "verdict": "pass"}),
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
        lambda rows: rows[0].update(step_checks=[]),
        lambda rows: rows[0]["step_checks"][0].update(status="unknown"),
        lambda rows: rows[0]["step_checks"][0].update(step=2),
    ],
)
def test_invalid_review_is_retryable_and_reuses_window_checkpoint(change, caplog):
    caplog.set_level("INFO")
    hub = ReviewHub([_draft("a", "检查响应头。", "检查响应头")], change)
    saved = []
    with pytest.raises(ModelError):
        extract_episode(hub, {"id": "ep"}, _messages(), on_window=saved.append)
    assert f"scope={SCOPE}" in caplog.text and "field=reviews" in caplog.text
    assert "category=validation" in caplog.text and "检查响应头" not in caplog.text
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
    assert result["draft_notes"][0]["reason"] == "experience_review_invalid_steps"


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
    assert review_drafts(hub, [draft], rows, [], 300, "zh") == [draft]
    (sent,) = hub.inputs(SCOPE)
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
            "attachments": [{"text": "Check headers"}],
        }
    ]
    assert review_drafts(hub, drafts, rows, [], 12000, "en") == drafts
    assert [len(batch["drafts"]) for batch in hub.inputs(SCOPE)] == [3, 1]
    assert all(p.startswith("[system]") for p in hub.prompts)


@pytest.mark.parametrize("body", ['{"reviews":[],"reviews":[]}', '{"outer":{"reviews":[]}'])
def test_never_rescue_an_ambiguous_or_truncated_judge_reply(body):
    class LLM:
        def generate(self, messages):
            return body

    with pytest.raises(ModelError):
        LLMBackend(LLM(), retries=0).generate(SCOPE, "prompt", None)
