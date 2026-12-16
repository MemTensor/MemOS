"""Decision-only prompts, checked at the same boundaries used by the worker."""

import json
import re

from unittest.mock import Mock

import pytest

from memos.project_memory import decision_status
from memos.project_memory.extract import (
    decision,
    experience,
    gates,
    repair,
    soft,
    summary,
    timeline,
)
from memos.project_memory.judge import JUDGE_LLM, LLMBackend, split_prompt


@pytest.fixture(autouse=True)
def use_space_mode(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "all")


def check_english(text):
    assert text.strip()
    assert not re.search(r"[\u3400-\u9fff]", text)


def test_decision_templates_preserve_source_and_time():
    llm = Mock()
    llm.generate.return_value = '{"drafts":[]}'
    source = "At the next review use a signed record. [用户] 这是原始证据。"
    inputs = {"episode": [{"id": "m", "role": "user", "content": source}]}
    prompt = decision.prompt({"decision_limit": "137"})
    LLMBackend(llm).generate(decision.SCOPE, prompt, inputs)
    system, user = llm.generate.call_args.args[0]
    assert system["role"] == "system" and user["role"] == "user"
    assert json.loads(user["content"]) == inputs
    check_english(prompt)
    text = system["content"]
    for term in (
        "137",
        "verbatim",
        "effective date",
        "metadata",
        "one-off",
        "rules",
        "agent_citations",
    ):
        assert term in text
    assert "{decision_limit}" not in text
    assert "normscope" not in text.lower()
    assert '"drafts":[]' in text.replace(" ", "")
    assert "chat_time" not in text
    example, _ = json.JSONDecoder().raw_decode(text[text.index('{"drafts":[{') :])
    (group,) = example["drafts"]
    assert set(group) == {"kind", "message_id", "rules"}
    first, second = group["rules"]
    assert first["quote"] != second["quote"]
    assert all(set(rule) == {"quote", "content"} for rule in (first, second))


def test_message_time_survives_extraction_and_reaches_status_judge():
    from memos.project_memory.extract.episode import extract_episode
    from tests.project_memory.test_add_extraction import Writer, row

    times = [f"2026-04-09T10:0{i}:00+00:00" for i in range(4)]
    episode = {"id": "e", "first_chat_time": times[0], "last_chat_time": times[-1]}
    texts = [
        "What is our reporting schedule?",
        "From now on, report monthly.",
        "Starting 2027-01-15, report weekly instead.",
        "Thanks!",
    ]
    messages = [
        row(str(i), "user", text, turn_id=str(i), chat_time=times[i])
        for i, text in enumerate(texts)
    ]
    groups = [
        {
            "kind": "decision",
            "message_id": str(i),
            "rules": [{"quote": texts[i], "content": texts[i]}],
        }
        for i in (1, 2)
    ]
    # Even a spurious model-supplied time must not override the source.
    groups[1]["rules"][0]["chat_time"] = "2027-01-15T00:00:00+00:00"
    writer = Writer({"episode_summary": "Reporting schedule", "drafts": groups})
    result = extract_episode(writer, episode, messages, entry_types=["decision"])
    (inputs,) = writer.inputs(decision.SCOPE)
    assert all("chat_time" not in msg for msg in inputs["episode"])
    drafts = result["drafts"]
    assert [d["origin"] for d in drafts] == ["member", "member"]
    assert [d["content"] for d in drafts] == texts[1:3]
    rows = decision_status._collect(
        "space", [{"topicless": True, "episodes": [{**episode, "drafts": drafts}]}]
    )
    assert [decision_status._statement(r)["chat_time"] for r in rows.values()] == times[1:3]


@pytest.mark.parametrize(
    ("category", "stored"), [("internal", "共同约定"), ("external", "对外约定"), ("scope", "范围")]
)
def test_category_preserves_storage_contract_and_source(category, stored):
    rule = {
        "category": category,
        "message_id": "wrong",
        "content": "Publish only approved records.",
        "quote": "只发布已批准的记录。",
    }
    group = {"kind": "decision", "message_id": "m", "rules": [rule]}
    assert decision.expand_rules([group]) == [
        dict(rule, category=stored, message_id="m", kind="decision")
    ]
    assert rule["category"] == category


def test_status_contract_and_scope_label():
    hub = Mock()
    hub.write.return_value = {"updates": [{"id": "n", "status": 0, "reason": "Approved"}]}
    decision_status.judge_batch(hub, [], [{"id": "n"}])
    _, prompt, _ = hub.write.call_args.args
    check_english(prompt)
    system, user = split_prompt(prompt)
    assert user == "{inputs}"
    for field in (
        "archived",
        "active",
        "conflict",
        "target_id",
        "scope_from",
        "scope_quote",
        "parent_decision_id",
        "existing_decisions",
        "new_decisions",
    ):
        assert field in system
    assert "unchanged" in system.lower()
    assert "English" in system
    assert decision_status._scoped("Use the new form.", "Recurring requests").isascii()
    assert decision_status._scoped("Use the new form.", None) == "Use the new form."


def test_status_example_is_valid_and_carries_only_the_missing_condition():
    prompt = decision_status.PROMPT
    example, _ = json.JSONDecoder().raw_decode(prompt[prompt.index('{"updates":') :])
    archived, active = example["updates"]
    hub = Mock()
    hub.write.return_value = example
    old = {
        "id": archived["id"],
        "content": "During peak hours, use route A.",
        "chat_time": "2025-01-01",
        "status": 0,
        "parent_decision_id": None,
    }
    new = {"id": active["id"], "content": "Switch to route B.", "chat_time": "2025-01-02"}
    decision = decision_status.judge_batch(hub, [old], [new])[new["id"]]
    assert decision.get("scope_from") == old["id"]
    assert decision.get("scope_quote") == "During peak hours"


def test_decision_checks_use_english_and_preserve_question_ids():
    draft = {"draft_id": "x"}
    questions = gates.decision_questions([draft])
    assert set(questions) == {"temporary:x", "preference:x", "statement:x"}
    calls = []

    def judge(scope, state, questions):
        calls.append((scope, state, questions))
        return {}

    judge(gates.DECISION_SCOPE, {}, questions)
    soft.quote_meaning(
        judge, {"message_id": "m", "content": "Use the new form."}, "Use the form", kind="decision"
    )
    soft.content_witnessed(judge, "Use 14 days", "Use two weeks", ["14"], "decision")
    assert len(calls) == 3
    llm = Mock()
    llm.generate.return_value = '{"answers":{}}'
    backend = LLMBackend(llm)
    for scope, state, q in calls:
        backend.answer(scope, state, q)
        system, user = llm.generate.call_args.args[0]
        check_english(system["content"])
        check_english(user["content"])
        assert all(k in user["content"] for k in q)
        assert "unsure" in system["content"]


def test_draft_repair_and_other_lanes_remain_separate(monkeypatch):
    hub = Mock()
    hub.write.return_value = {}
    repair.repair_draft(hub, {"kind": "decision"}, "quote_not_found")
    check_english(hub.write.call_args.args[1])
    repair.repair_draft(hub, {"kind": "experience"}, "quote_not_found")
    assert hub.write.call_args.args[1] == repair.DRAFT_REPAIR
    other = [spec.prompt({}) for spec in (experience, timeline, summary)]
    llm = Mock()
    llm.generate.return_value = '{"answers":{}}'
    backend = LLMBackend(llm)
    backend.answer("episode.content.witnessed.experience", {}, {})
    assert llm.generate.call_args.args[0][0]["content"] == split_prompt(JUDGE_LLM)[0]
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "legacy")
    assert [spec.prompt({}) for spec in (experience, timeline, summary)] == other
    backend.answer(gates.DECISION_SCOPE, {}, {})
    assert llm.generate.call_args.args[0][0]["content"] == split_prompt(JUDGE_LLM)[0]
    assert decision.prompt({}) == decision._PROMPT.replace("{decision_limit}", "")
    repair.repair_draft(hub, {"kind": "decision"}, "quote_not_found")
    assert hub.write.call_args.args[1] == repair.DRAFT_REPAIR


@pytest.mark.parametrize("origin", ["member", "adopted"])
def test_no_separate_authorize_question_or_veto(origin):
    from memos.project_memory.judge import Answer

    draft = {"draft_id": "x", "origin": origin}
    assert set(gates.decision_questions([draft])) == {"temporary:x", "preference:x", "statement:x"}
    assert gates.drop_decision({"authorize:x": Answer("authorize:x", "no")}, draft) is None


@pytest.mark.parametrize(
    ("primary", "explicit_context"), [("m1", False), ("m2", False), ("m2", True)]
)
def test_combined_timeout_uses_both_member_messages(primary, explicit_context):
    from memos.project_memory.add_commit import DraftWitnessError, _assert_witnesses
    from memos.project_memory.extract.episode import extract_episode
    from memos.project_memory.judge import Answer
    from tests.project_memory.test_add_extraction import GateJudge, row

    texts = {"m1": "所有 API 超时时间统一为 30 秒。", "m2": "支付 API 超时时间改为 60 秒。"}
    messages = [row(mid, "user", text, turn_id=mid) for mid, text in texts.items()]
    content = (
        "All APIs time out after 30 seconds except payment APIs, which time out after 60 seconds."
    )
    rule = {"quote": texts[primary], "content": content}
    if explicit_context:
        rule["context"] = [{"message_id": "m1", "quote": texts["m1"]}]
    output = {
        "episode_summary": "Timeout change",
        "drafts": [{"kind": "decision", "message_id": primary, "rules": [rule]}],
    }

    def decide(scope, state, questions):
        if scope == "episode.content.witnessed.decision":
            supported = all(t in state["witness"] for t in texts.values())
            return {"faithful": Answer("faithful", "yes" if supported else "no")}
        return {}

    hub = GateJudge(output, decide)
    episode = {"id": "e"}
    result = extract_episode(hub, episode, messages, entry_types=["decision"])
    (draft,) = result["drafts"]
    assert draft["content"] == content
    assert draft["quote"] == texts[primary]
    assert draft["source_refs"][0]["message_id"] == primary
    assert not result["draft_notes"]
    assert {e["ref"]["message_id"]: e["quote"] for e in draft["evidence"]} == texts
    rows = decision_status._collect(
        "space", [{"topicless": True, "episodes": [{**episode, "drafts": [draft]}]}]
    )
    (record,) = rows.values()
    assert {s["message_id"]: s["quote"] for s in record["extra"]["sources"]} == texts
    assert sum(s == "episode.content.witnessed.decision" for s, *_ in hub.asked) == 1
    (state,) = [state for s, state, _ in hub.asked if s == gates.DECISION_SCOPE]
    other = "m1" if primary == "m2" else "m2"
    assert state["drafts"][0]["member_context"] == [texts[other]]
    committed = {**episode, "drafts": [draft], "messages": messages}
    _assert_witnesses(None, committed)
    messages[0 if other == "m1" else 1]["content"] = "unrelated"
    with pytest.raises(DraftWitnessError, match="member context"):
        _assert_witnesses(None, committed)


@pytest.mark.parametrize(
    ("role", "fields", "include"),
    [
        ("user", {}, True),
        ("assistant", {}, False),
        ("tool", {}, False),
        ("user", {"origin_task_id": "another-add"}, False),
        ("user", {"origin_user_id": "someone-else"}, False),
    ],
)
def test_unrelated_number_is_not_evidence_for_a_timeout(role, fields, include):
    from memos.project_memory.extract.episode import extract_episode
    from memos.project_memory.judge import Answer
    from tests.project_memory.test_add_extraction import GateJudge, row

    unrelated = "Retry uploads 30 times."
    quote = "Payment timeout is 60 seconds."
    output = {
        "episode_summary": "Timeout",
        "drafts": [
            {
                "kind": "decision",
                "message_id": "m2",
                "quote": quote,
                "content": "Default timeout is 30 seconds. Payment timeout is 60 seconds.",
            }
        ],
    }
    messages = [dict(row("m1", role, unrelated, turn_id="t1"), **fields), row("m2", "user", quote)]
    hub = GateJudge(output, lambda *_: {"faithful": Answer("faithful", "no")})
    result = extract_episode(hub, {"id": "e"}, messages, entry_types=["decision"])
    (state,) = [state for s, state, _ in hub.asked if s == "episode.content.witnessed.decision"]
    assert (unrelated in state["witness"]) == include
    (draft,) = result["drafts"]
    assert draft["content"] == quote
    assert len(draft["evidence"]) == 1
    assert result["draft_notes"][0]["reason"] == "content_replaced_by_quote"


def test_adopted_statement_can_see_the_verified_prior_proposal():
    from memos.project_memory.extract.episode import extract_episode
    from tests.project_memory.test_add_extraction import GateJudge, row

    member = row("yes", "user", "就按这个方案。")
    prior = row("plan", "assistant", "支付 API 统一超时 60 秒。", task="prior")
    proposed = {
        "kind": "decision",
        "message_id": "yes",
        "origin": "adopted",
        "quote": member["content"],
        "content": "Payment APIs time out after 60 seconds.",
        "context": [{"message_id": "plan", "quote": prior["content"]}],
    }
    hub = GateJudge({"episode_summary": "Timeout", "drafts": [proposed]}, lambda *_: {})
    result = extract_episode(hub, {"id": "e"}, [member], [prior], entry_types=["decision"])
    assert result["drafts"][0]["origin"] == "adopted"
    (state,) = [state for s, state, _ in hub.asked if s == gates.DECISION_SCOPE]
    assert state["drafts"][0]["agent_quotes"] == [prior["content"]]
