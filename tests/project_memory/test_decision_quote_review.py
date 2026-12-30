"""Only unsupported decision drafts need a second look at their source."""

import json

from unittest.mock import Mock

import pytest

from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.judge import LLMBackend, ModelError, ModelHub, ModelOutputError
from tests.project_memory import test_add_store, test_add_topics
from tests.project_memory.helpers import drain
from tests.project_memory.test_add_extraction import Writer, row
from tests.project_memory.test_add_runtime import _runtime


REVIEW = "episode.review.decision"
EXTRACT = "episode.extract.decision"
COMPLAINT = "怎么又打开了这个页面，启动时总是跳错地方吗？\n[image 1]"
RULE = "报表超时统一设为 30 秒。"
REWRITTEN = "报表的统一超时时间为 30 秒。"
add_store = test_add_store.add_store
space = test_add_topics.space


def candidate(mid, quote, content):
    return {"kind": "decision", "message_id": mid, "quote": quote, "content": content}


class Reviewer(Writer):
    def __init__(self, drafts, verdicts):
        super().__init__({"episode_summary": "入口和报表", "drafts": drafts})
        self.verdicts = verdicts

    def write(self, scope, prompt, inputs):
        if scope != REVIEW:
            return super().write(scope, prompt, inputs)
        self.calls.append((scope, inputs))
        self.prompts.append(prompt)
        if isinstance(self.verdicts, Exception):
            raise self.verdicts
        return {"reviews": self.verdicts}


def run(hub, *messages, **kwargs):
    return extract_episode(hub, {"id": "e"}, list(messages), entry_types=["decision"], **kwargs)


def test_feedback_with_image_is_not_a_route_decision_and_does_not_retry():
    draft = candidate("m", COMPLAINT, "入口应从 /main/chat/ 改为 /team/home/。")
    hub = Reviewer([draft], [{"id": 1, "standalone": False}])
    result = run(hub, row("m", "user", COMPLAINT), row("a", "assistant", "改为 /team/home/。"))
    assert result["drafts"] == []
    assert result["extract_status"] == "skipped"
    assert result["dropped_drafts"] == 1
    assert [n["reason"] for n in result["draft_notes"]] == ["not_a_decision_statement"]
    assert len(hub.inputs(EXTRACT)) == len(hub.inputs(REVIEW)) == 1
    assert "/team/home/" not in json.dumps(hub.inputs(REVIEW))


def test_clause_filter_runs_before_quote_review():
    execution = "帮我在本机准备一个演示副本。"
    raw = {
        "clauses": [
            {"id": 1, "message_id": "a", "intent": "execution"},
            {"id": 1, "message_id": "b", "intent": "decision"},
        ],
        "drafts": [
            {**candidate("a", execution, "演示目录设为 /demo/work/。"), "clause_id": 1},
            {**candidate("b", RULE, "报表超时为 80 秒。"), "clause_id": 1},
        ],
    }
    llm = Mock()
    llm.generate.side_effect = [
        json.dumps(raw),
        json.dumps({"reviews": [{"id": 1, "standalone": True, "content": REWRITTEN}]}),
    ]
    model = ModelHub(llm, jev={})

    def write(scope, prompt, inputs):
        if scope == "episode.summary":
            return {"episode_summary": "报表"}
        return model.write(scope, prompt, inputs)

    hub = Mock()
    hub.judge.return_value = {}
    hub.write.side_effect = write
    result = run(hub, row("a", "user", execution), row("b", "user", RULE))
    assert [d["content"] for d in result["drafts"]] == [REWRITTEN]
    reviews = [c.args[2] for c in hub.write.call_args_list if c.args[0] == REVIEW]
    assert [[item["quote"] for item in r["candidates"]] for r in reviews] == [[RULE]]
    assert llm.generate.call_count == 2


def test_review_only_unverified_decisions_and_keep_the_original_evidence():
    valid = "批量导出默认关闭。"
    hub = Reviewer(
        [
            candidate("a", COMPLAINT, "默认入口改成 /team/home/。"),
            candidate("b", RULE, "报表超时为 80 秒。"),
            candidate("c", valid, valid),
        ],
        [{"id": 2, "standalone": True, "content": REWRITTEN}, {"id": 1, "standalone": False}],
    )
    result = run(
        hub,
        row("a", "user", COMPLAINT),
        row("b", "user", RULE + "怎么验证？"),
        row("c", "user", valid),
    )
    (request,) = hub.inputs(REVIEW)
    assert [item["quote"] for item in request["candidates"]] == [COMPLAINT, RULE]
    assert [d["content"] for d in result["drafts"]] == [REWRITTEN, valid]
    assert result["drafts"][0]["evidence"][0]["quote"] == RULE
    assert result["dropped_drafts"] == 1
    assert [n["reason"] for n in result["draft_notes"]] == [
        "not_a_decision_statement",
        "decision_regenerated",
    ]


@pytest.mark.parametrize(
    "answer",
    [
        [],
        [{"id": 1, "standalone": "false"}],
        [{"id": 2, "standalone": True}],
        [{"id": 1, "standalone": True}, {"id": 1, "standalone": False}],
        [{"id": 1, "standalone": True}],
        [{"id": 1, "standalone": True, "content": RULE}],
        [{"id": 1, "standalone": True, "content": RULE.replace(" ", "").rstrip("。")}],
        [{"id": 1, "standalone": True, "content": "Timeout set to 91 seconds."}],
        ModelError("unavailable"),
    ],
)
def test_review_failure_cannot_publish_the_quote_or_repeat_extraction(answer):
    hub = Reviewer([candidate("m", RULE, "报表超时为 80 秒。")], answer)
    result = run(hub, row("m", "user", RULE))
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "decision_review_failed"
    assert len(hub.inputs(EXTRACT)) == 1
    assert len(hub.inputs(REVIEW)) == 2


def test_supported_decision_and_clear_question_do_not_need_a_review():
    for quote, content, expected in [(RULE, RULE, [RULE]), ("超时多少秒？", "超时为 80 秒。", [])]:
        hub = Reviewer([candidate("m", quote, content)], [])
        result = run(hub, row("m", "user", quote))
        assert [d["content"] for d in result["drafts"]] == expected
        assert not hub.inputs(REVIEW)
        assert len(hub.inputs(EXTRACT)) == 1


def test_checkpoint_restores_pending_review_without_repeating_the_decision_call():
    message = row("m", "user", COMPLAINT)
    draft = candidate("m", COMPLAINT, "默认入口改成 /team/home/。")
    snapshots = []
    run(Reviewer([draft], [{"id": 1, "standalone": False}]), message, on_window=snapshots.append)
    saved = snapshots[-1]
    assert saved["draft_notes"][0]["reason"] == "decision_quote_pending"
    hub = Reviewer([], [{"id": 1, "standalone": False}])
    result = run(hub, message, checkpoint=saved)
    assert not result["drafts"] and not hub.inputs(EXTRACT)
    assert len(hub.inputs(REVIEW)) == 1
    assert result["draft_notes"][0]["reason"] == "not_a_decision_statement"
    assert saved["draft_notes"][0]["reason"] == "decision_quote_pending"


def test_candidates_from_two_extraction_windows_share_one_review():
    hub = Reviewer(
        [candidate("m1", RULE, "超时为 80 秒。")],
        [{"id": 1, "standalone": True, "content": REWRITTEN}, {"id": 2, "standalone": False}],
    )
    hub.answers += (
        {
            "episode_summary": "入口",
            "drafts": [candidate("m2", COMPLAINT, "默认入口改为 /team/home/。")],
        },
    )
    result = run(
        hub,
        row("m1", "user", RULE + " " + "a" * 700, turn_id="first"),
        row("m2", "user", "b" * 700 + " " + COMPLAINT, turn_id="second"),
        input_budget=500,
    )
    assert len(hub.inputs(EXTRACT)) == 2
    assert len(hub.inputs(REVIEW)) == 1
    assert [d["content"] for d in result["drafts"]] == [REWRITTEN]


def test_oversized_quote_is_not_approved_from_a_truncated_excerpt():
    quote = "Good. " * 80 + "Wait for approval."
    hub = Reviewer([candidate("m", quote, "Approved for 800 users.")], [])
    result = run(hub, row("m", "user", quote), input_budget=300)
    assert not hub.inputs(REVIEW)
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "decision_review_failed"


def test_copying_an_agent_clause_cannot_turn_feedback_into_a_rule():
    feedback = "导出又卡住了。"
    response = "下次改成后台处理。"
    hub = Reviewer(
        [candidate("m", feedback, feedback + response)],
        [{"id": 1, "standalone": False}],
    )
    result = run(hub, row("m", "user", feedback), row("a", "assistant", response))
    assert not result["drafts"]
    assert len(hub.inputs(REVIEW)) == 1
    assert response not in json.dumps(hub.inputs(REVIEW), ensure_ascii=False)


def test_malformed_review_is_one_provider_attempt():
    llm = Mock()
    llm.generate.return_value = '{"reviews":[],"reviews":[]}'
    with pytest.raises(ModelOutputError):
        LLMBackend(llm, retries=2).generate(REVIEW, "[system]\nCheck\n[user]\n{inputs}", {})
    llm.generate.assert_called_once()


def test_rejected_feedback_never_reaches_decision_status(add_store, project_db, space):
    hub = test_add_topics.hub_for()
    original = hub.write.side_effect

    def write(scope, prompt, inputs):
        if scope == EXTRACT:
            mid = inputs["episode"][0]["id"]
            return {"drafts": [candidate(mid, COMPLAINT, "入口改为 /team/home/。")]}
        if scope == REVIEW:
            return {"reviews": [{"id": 1, "standalone": False}]}
        return original(scope, prompt, inputs)

    hub.write.side_effect = write
    runtime = _runtime(add_store, project_db, hub)
    eid = test_add_topics._add(runtime.acceptance, "feedback", COMPLAINT)
    assert drain(project_db, runtime.steps) == 2
    with add_store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT drafts, organize_result->'extract' AS extract FROM add_jobs WHERE episode_id=%s",
            (eid,),
        )
        job = cur.fetchone()
    assert job["drafts"] == []
    assert job["extract"]["status"] == "skipped"
    assert job["extract"]["draft_notes"][0]["reason"] == "not_a_decision_statement"
    scopes = [call.args[0] for call in hub.write.call_args_list]
    assert scopes.count(EXTRACT) == scopes.count(REVIEW) == 1
    assert "dec.status" not in scopes


def test_regeneration_retries_only_unresolved_rules_and_keeps_their_sources():
    second = "导出只保留最近 7 天。"
    hub = Reviewer(
        [candidate("a", RULE, "报表超时为 80 秒。"), candidate("b", second, "导出 30 天。")],
        [
            {"id": 1, "standalone": True, "content": REWRITTEN},
            {"id": 2, "standalone": True, "content": "导出 300 天。"},
        ],
    )
    original = hub.write

    def write(scope, prompt, inputs):
        if scope == REVIEW and hub.inputs(REVIEW):
            assert [c["id"] for c in inputs["candidates"]] == [2]
            hub.verdicts = [{"id": 2, "standalone": True, "content": "导出范围为最近 7 天。"}]
        return original(scope, prompt, inputs)

    hub.write = write
    result = run(hub, row("a", "user", RULE), row("b", "user", second))
    assert len(hub.inputs(REVIEW)) == 2
    assert [(d["content"], d["quote"]) for d in result["drafts"]] == [
        (REWRITTEN, RULE),
        ("导出范围为最近 7 天。", second),
    ]
    assert result["dropped_drafts"] == 0


@pytest.mark.parametrize("invalid", [1, 2])
def test_extraction_and_rewrite_share_attempts_across_checkpoints(invalid):
    missing = candidate("m", "unknown quote", "报表超时为 80 秒。")
    unsupported = candidate("m", RULE, "报表超时为 80 秒。")
    hub = Reviewer([missing], [])
    hub.answers = hub.answers * invalid + ({"drafts": [unsupported]},)
    snapshots = []
    message = row("m", "user", RULE)
    result = run(hub, message, on_window=snapshots.append)
    assert not result["drafts"]
    assert len(hub.inputs(EXTRACT)) == invalid + 1
    assert len(hub.inputs(REVIEW)) == 2 - invalid
    resumed = Reviewer([], [])
    assert not run(resumed, message, checkpoint=snapshots[-1])["drafts"]
    assert not resumed.inputs(EXTRACT)
    assert len(resumed.inputs(REVIEW)) == 2 - invalid
