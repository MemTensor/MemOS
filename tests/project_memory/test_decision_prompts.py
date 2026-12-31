"""Decision-only prompts, checked at the same boundaries used by the worker."""

import json
import re

from unittest.mock import Mock

import pytest

from memos.project_memory import decision_prompts, decision_status
from memos.project_memory.extract import (
    decision,
    experience,
    repair,
    summary,
    timeline,
)
from memos.project_memory.judge import JUDGE_LLM, LLMBackend, split_prompt


@pytest.mark.parametrize("mode", [None, "legacy", "all"])
def test_decision_always_uses_space_prompt(monkeypatch, mode):
    if mode is None:
        monkeypatch.delenv("PROJECT_MEMORY_DECISION_MODE", raising=False)
    else:
        monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", mode)
    prompt = decision.prompt({})
    assert "same language as the input text" in prompt
    assert '"rules"' in prompt


def check_english(text):
    assert text.strip()
    assert not re.search(r"[\u3400-\u9fff]", text)


@pytest.mark.parametrize("partial", ["true", "false"])
def test_decision_templates_preserve_source_and_time(monkeypatch, partial):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", partial)
    llm = Mock()
    llm.generate.return_value = '{"drafts":[]}'
    source = "Use signed records for reviews. 支付 API 超时统一设为 60 秒。"
    inputs = {"episode": [{"id": "m", "role": "user", "content": source}]}
    prompt = decision.prompt({"decision_limit": "137"})
    LLMBackend(llm).generate(decision.SCOPE, prompt, inputs)
    system, user = llm.generate.call_args.args[0]
    assert system["role"] == "system" and user["role"] == "user"
    assert json.loads(user["content"]) == inputs
    check_english(prompt)
    text = system["content"]
    assert "in English" not in text
    assert "same language as the input text" in text
    assert "each rule" in text
    assert "another member or agent taking over the work" in text
    assert "committed" in text and "single milestone" in text
    assert "assignment of responsibility for a milestone" not in text
    assert "even if the question has no question mark" in text
    assert "the theme change" in text
    assert "If no target or several fit" in text
    assert "essential condition or required unit is missing" in text
    assert "Keep clear decisions from the same or earlier messages" in text
    assert 'Only roles "user" and "member"' in text
    assert "cited member quotes alone" in text
    assert "explicitly accepted proposal" in text
    assert "surrounding messages" not in text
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
    assert all(set(rule) == {"subject", "quote", "content"} for rule in (first, second))


@pytest.mark.parametrize("partial", ["true", "false"])
def test_decision_separates_project_outcomes_from_execution(monkeypatch, partial):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", partial)
    system, _ = split_prompt(decision.prompt({}))
    text = " ".join(system.split())
    assert "resolve what was accepted" in text
    assert "Evaluate any following execution steps independently" in text
    assert "a single deliverable" in text and "a single owner" in text
    assert "the current executor" in text and "personal workspace" in text
    assert "even if mandatory" in text and "persistent artifacts" in text
    assert "explicitly makes the method a project requirement" in text
    assert "Never promote an execution step" in text
    assert 'agent proposal in prior, cite it in context and use origin "adopted"' in text


@pytest.mark.parametrize("partial", ["true", "false"])
def test_decision_clause_contract(monkeypatch, partial):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", partial)
    system, user = split_prompt(decision.prompt({}))
    assert user == "{inputs}"
    assert 'with "clauses" FIRST' in system
    assert "Even a short response gets its own clause" in " ".join(system.split())
    example = json.JSONDecoder().raw_decode(system[system.index('{"clauses":[') :])[0]
    assert [c["intent"] for c in example["clauses"]] == ["decision", "execution"]
    rule = example["drafts"][0]["rules"][0]
    assert rule["clause_id"] == example["clauses"][0]["id"]
    assert rule["origin"] == "adopted" and rule["context"][0]["message_id"] == "p7"


def test_decision_clause_filter():
    import copy

    def clause(i, t, mid="m"):
        return {"id": i, "message_id": mid, "intent": t, "quote": f"q{i}"}

    def rule(i, mid="m"):
        return {"message_id": mid, "clause_id": i, "quote": f"q{i}", "kind": "decision"}

    cs = [clause(1, "decision"), clause(2, "execution"), clause(3, "other")]
    orig = copy.deepcopy(cs)
    good = rule(1)
    tests = [
        (cs, [good, rule(2), rule(3)], [good], ["execution", "other"]),
        (cs, [good], [good], []),
        (cs, [rule(2)], [], ["execution"]),
        (cs, [rule(3)], [], ["other"]),
        (cs, [rule(1, "b")], [], ["other_message"]),
        (cs, [{"message_id": "m"}], [], ["bad_id"]),
        (cs, [rule(99)], [], ["unlinked"]),
        (cs + cs[:1], [good], [], ["duplicate"]),
        ([*cs, clause(1, "decision", "b")], [good, rule(1, "b")], [good, rule(1, "b")], []),
        ([*cs, clause(1, "execution", "b")], [good, rule(1, "b")], [good], ["execution"]),
        (cs + cs[:1], [rule(1, "b")], [], ["other_message"]),
        (cs + [clause(1, "decision", "b")] * 2, [good, rule(1, "b")], [good], ["duplicate"]),
        ([], [good], [], ["unlinked"]),
        (None, [good], [], ["unlinked"]),
        (cs, [rule(True)], [], ["bad_id"]),
        ([clause(1, "x")], [good], [], ["unknown_intent"]),
        (cs, [], [], []),
        (cs, [rule("1")], [rule("1")], []),
        (cs, [dict(good, quote="different")], [dict(good, quote="different")], []),
    ]
    for i, (clauses, raw, valid, reasons) in enumerate(tests):
        kept, drops = decision.filter_rules(clauses, raw)
        assert kept == valid and [d["reason"] for d in drops] == reasons, (i, kept, drops)
    assert cs == orig


def test_decision_hub_reports_clause_rejections_without_retry_or_member_text(caplog):
    from memos.project_memory.judge import ModelHub

    llm = Mock()
    hub = ModelHub(llm, jev={})
    llm.generate.return_value = json.dumps(
        {
            "clauses": [
                {"id": 1, "message_id": "m", "intent": "execution"},
                {"id": 2, "message_id": "m", "intent": "other"},
            ],
            "drafts": [
                {
                    "kind": "decision",
                    "message_id": "m",
                    "rules": [
                        {"quote": "private-text"},
                        {},
                        {"clause_id": 1},
                        {"clause_id": 2},
                        {"clause_id": 3},
                    ],
                }
            ],
        }
    )
    with caplog.at_level("INFO"):
        result = hub.write(decision.SCOPE, decision.prompt({}), {})
        assert result["drafts"] == []
        assert [e["reason"] for e in result["clause_errors"]] == [
            "clause_bad_id",
            "clause_bad_id",
            "clause_unlinked",
        ]
        assert "private-text" not in str(result)
    assert llm.generate.call_count == 1
    assert "private-text" not in caplog.text
    issues = [r.message for r in caplog.records if "event=model_issue" in r.message]
    assert len(issues) == 2
    assert all("field=clauses" in line and "action=filter" in line for line in issues)
    assert any("category=bad_id" in line and "count=2" in line for line in issues)
    assert any("category=unlinked" in line and "count=1" in line for line in issues)
    for reason in ("execution", "other"):
        assert f"reason={reason} count=1" in caplog.text


def test_decision_hub_filters_execution_before_source_validation():
    from memos.project_memory.judge import ModelHub

    llm = Mock()
    hub = ModelHub(llm, jev={})
    group = {
        "kind": "decision",
        "message_id": "m",
        "rules": [
            {
                "clause_id": 1,
                "quote": "Agreed.",
                "content": "Require sign-off.",
                "origin": "adopted",
                "context": [{"message_id": "p", "quote": "Require sign-off."}],
            },
            {"clause_id": 2, "quote": "Open my copy.", "content": "Open my copy."},
        ],
    }
    answer = {
        "clauses": [
            {"id": 1, "message_id": "m", "intent": "decision"},
            {"id": 2, "message_id": "m", "intent": "execution"},
        ],
        "drafts": [group],
    }
    llm.generate.return_value = json.dumps(answer)
    result = hub.write(decision.SCOPE, decision.prompt({}), {})
    assert result == {"drafts": decision.expand_rules([group])[:1]}
    assert hub.write("episode.extract.experience", "{inputs}", {}) == answer
    llm.generate.return_value = json.dumps({"drafts": [group]})
    result = hub.write(decision.SCOPE, decision.prompt({}), {})
    assert result["drafts"] == []
    assert [e["reason"] for e in result["clause_errors"]] == ["clause_unlinked"] * 2
    # Leave a malformed drafts envelope for the existing S2 schema retry.
    llm.generate.return_value = '{"drafts":null}'
    assert hub.write(decision.SCOPE, decision.prompt({}), {}) == {"drafts": None}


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
    hub.write.return_value = {"actions": [{"id": "n", "action": "create"}]}
    decision_status.judge_batch(hub, [], [{"id": "n"}])
    _, prompt, _ = hub.write.call_args.args
    check_english(prompt)
    system, user = split_prompt(prompt)
    assert user == "{inputs}"
    for field in (
        "create",
        "modify",
        "overwrite",
        "conflict",
        "target_id",
        "updated_content",
        "inherit_from",
        "parent_decision_id",
        "existing_decisions",
        "new_decisions",
    ):
        assert field in system
    assert "unchanged" in system.lower()
    assert "one action per new ID" in system
    assert "write_type" not in system
    assert "adopted_proposals" in system and "explicit acceptance" in system
    assert "for a particular milestone counts" not in system
    assert '"action":"reject"' in system
    assert "one-off execution" in system and "pure questions" in system
    assert "single deliverable" in system
    assert '"actions"' in system and '"action":"join"' in system
    assert '"updates"' not in system and '"joins"' not in system
    assert "language of the corresponding decision" in system
    assert decision_status._scoped("Use the new form.", "Recurring requests").isascii()
    assert decision_status._scoped("Use the new form.", None) == "Use the new form."


def test_partial_update_keeps_the_original_decision_language():
    hub = Mock()
    hub.write.return_value = {
        "actions": [{"id": "n", "action": "create", "reason": "已确认"}],
        "partial_replacements": [],
    }
    decision_status.judge_batch(hub, [], [{"id": "n"}], retained={})
    _, prompt, _ = hub.write.call_args.args
    check_english(prompt)
    assert "retained content in the language of the original decision" in prompt
    assert "in the source language" in prompt


def _status_examples(prompt: str) -> list[dict]:
    return [
        json.JSONDecoder().raw_decode(prompt[m.start() :])[0]
        for m in re.finditer(r'\{"actions":', prompt)
    ]


def test_status_example_is_valid_and_carries_only_the_missing_condition():
    example = next(
        item
        for item in _status_examples(decision_status.PROMPT)
        if any("inherit_from" in action for action in item["actions"])
    )
    (amendment,) = example["actions"]
    assert amendment["action"] == "modify"
    hub = Mock()
    hub.write.return_value = example
    old = {
        "id": amendment["target_id"],
        "content": "Only staff may publish. Guests excluded. Approval lasts one day.",
        "quote": "Only staff may publish. Guests excluded. Approval lasts one day.",
        "chat_time": "2025-01-01",
        "status": 0,
        "parent_decision_id": None,
    }
    new = {"id": amendment["id"], "content": "Also allow auditors.", "chat_time": "2025-01-02"}
    decision = decision_status.judge_batch(hub, [old], [new])[new["id"]]
    assert amendment["inherit_from"] == [old["id"]]
    assert decision["inherit_from"] == [(old["id"], 0)]
    assert "only staff and auditors" in decision["updated_content"]
    assert "Guests remain excluded" in decision["updated_content"]
    assert "one day" in decision["updated_content"]


@pytest.mark.parametrize("partial", [False, True])
@pytest.mark.parametrize("screened", [False, True])
def test_action_examples_share_one_contract(partial, screened):
    prompt = decision_prompts.status_prompt(partial=partial, screened=screened)
    examples = _status_examples(prompt)
    assert {item["action"] for x in examples for item in x["actions"]} == {
        "create",
        "overwrite",
        "modify",
        "join",
        "conflict",
        "reject",
    }
    for example in examples:
        assert "selection" not in example
        assert bool(example.get("partial_replacements")) == ("retained_verified" in example)
        actions = example["actions"]
        assert len({item["id"] for item in actions}) == len(actions)
        assert all("write_type" not in item for item in actions)
        if any(item["action"] == "reject" for item in actions):
            choice, rejected = actions
            assert choice["action"] == "create"
            assert rejected["action"] == "reject" and rejected["reason"]
            assert set(rejected) == {"id", "action", "reason"}
        elif "partial_replacements" not in example:
            assert len(actions) == 1
    assert any(
        item["actions"] == [{"id": "d1", "action": "join", "target_id": "d0"}] for item in examples
    )
    conflict = next(item for item in examples if item["actions"][0]["action"] == "conflict")
    hub = Mock()
    hub.write.return_value = conflict
    old = {"id": "d0", "content": "Limit is 5", "author_name": "Ann", "status": 0}
    new = {"id": "d1", "content": "Limit is 8", "author_name": "Ben"}
    changes = decision_status.judge_batch(hub, [old], [new])
    assert set(changes) == {"d1"}
    assert changes["d1"]["status"] == decision_status.CONFLICT
    assert changes["d1"]["target_id"] == "d0"


def test_split_example_lets_the_writer_retire_the_earlier_draft():
    from tests.project_memory.test_decision_status import event

    prompt = decision_prompts.status_prompt(partial=True, screened=False)
    example = next(x for x in _status_examples(prompt) if x.get("partial_replacements"))
    (split,) = example["partial_replacements"]
    assert "replaced_by" not in split and "ref" not in split["retained"][0]
    assert example["actions"] == [
        {"id": "d0", "action": "create"},
        {"id": "d1", "action": "modify", "target_id": "d0"},
    ]
    old, new = "All reports are due on Monday.", "Finance reports are now due on Friday."
    drafts = [
        dict(event("d0", 1), content=old, quote=old),
        dict(event("d1", 2), content=new, quote=new),
    ]
    hub, parts = Mock(), {}
    hub.write.return_value = example
    result = decision_status.judge_batch(hub, [], drafts, retained=parts, isolate_actions=True)
    assert result["d0"]["status"] == decision_status.ARCHIVED
    assert result["d1"]["status"] == decision_status.ACTIVE
    assert parts["R1"]["content"] == "All non-finance reports are due on Monday."
    hub.write.assert_called_once()


def test_draft_repair_and_other_lanes_remain_separate(monkeypatch):
    hub = Mock()
    hub.write.return_value = {}
    draft = {"kind": "decision", "quote": "支付 API 超时改为 60 秒。"}
    repair.repair_draft(hub, draft, "quote_not_found")
    _, prompt, inputs = hub.write.call_args.args
    check_english(prompt)
    assert "same language as the input text" in prompt
    assert inputs["draft"]["quote"] == draft["quote"]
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
    backend.answer("other.scope", {}, {})
    assert llm.generate.call_args.args[0][0]["content"] == split_prompt(JUDGE_LLM)[0]
    assert decision.prompt({}) == decision_prompts.EXTRACT.replace("{decision_limit}", "")
    repair.repair_draft(hub, {"kind": "decision"}, "quote_not_found")
    assert hub.write.call_args.args[1] == decision_prompts.REPAIR


def test_exclusions_and_rejected_alternatives_have_distinct_roles():
    prompt = decision_prompts.EXTRACT
    assert "explicit exclusions" in prompt
    assert "unadopted alternative" in prompt
    assert "unadopted alternative" in decision_prompts.EXTRACT
    assert "unadopted alternative" in decision_prompts.STATUS
    assert "overrides earlier terms" in decision_prompts.EXTRACT


def test_group_context_cannot_override_or_spread_to_multiple_rules():
    group = {"kind": "decision", "message_id": "m", "context": [{"message_id": "a"}]}
    first = {"quote": "first", "context": []}
    assert decision.expand_rules([{**group, "rules": [first]}])[0]["context"] == []
    rules = decision.expand_rules([{**group, "rules": [first, {"quote": "second"}]}])
    assert "context" not in rules[1]


@pytest.mark.parametrize("partial", [False, True])
def test_selection_and_late_instructions_follow_the_shared_write_rules(partial):
    base = decision_prompts.status_prompt(screened=False, partial=partial)
    extended = decision_prompts.status_prompt(
        screened=True, partial=partial, late=True, inline=True
    )
    assert split_prompt(extended)[0].startswith(split_prompt(base)[0])
    assert "scope_quote" in base
    assert "the usual case" not in base and "modify: rare" not in base
    assert 'write_type "overwrite", updated_content' not in decision_prompts.REWRITE_RETRY


def test_inline_ruling_example_closes_all_positions_including_the_winning_objection():
    from memos.project_memory.decision_select import inline_instructions
    from tests.project_memory.test_decision_status import event

    example = next(
        x
        for x in _status_examples(inline_instructions())
        if x["actions"][0]["action"] == "overwrite"
    )
    assert example == {"actions": [{"id": "d3", "action": "overwrite", "target_id": "d0"}]}
    old = [
        dict(event("d0", 1), content="Limit 5"),
        dict(event("d1", 2, 2), parent_decision_id="d0", content="Limit 8"),
        dict(event("d2", 3, 2), parent_decision_id="d0", content="Limit 7"),
    ]
    hub = Mock()
    hub.write.return_value = example
    result = decision_status.judge_batch(
        hub,
        old,
        [dict(event("d3", 4), content="The team agreed on 8")],
        history_matches={"d3": [{"id": "d0", "pending": True}]},
        isolate_actions=True,
    )
    assert result["d3"]["write_type"] == "overwrite"
    assert result["d3"]["status"] == decision_status.ACTIVE
    for row in old:
        change = result[row["id"]]
        assert change["status"] == decision_status.ARCHIVED
        assert change["target_id"] == "d3"
    hub.write.assert_called_once()


def test_inline_support_example_joins_vote_without_parent_selection():
    from memos.project_memory.decision_select import inline_instructions
    from tests.project_memory.test_decision_status import event

    prompt = inline_instructions()
    example = next(x for x in _status_examples(prompt) if x["actions"][0]["action"] == "join")
    assert example == {"actions": [{"id": "d3", "action": "join", "target_id": "d1"}]}
    hub = Mock()
    hub.write.return_value = example
    result = decision_status.judge_batch(
        hub,
        [event("d0", 1), dict(event("d1", 2, 2), parent_decision_id="d0")],
        [dict(event("d3", 3), user_ids=["Dan"])],
        history_matches={"d3": [{"id": "d0", "pending": True}]},
        isolate_actions=True,
    )
    assert result == {"d3": {"join": "d1"}}
    hub.write.assert_called_once()
    assert "Never join an objection" not in hub.write.call_args.args[1]


def test_personal_withdrawal_example_joins_parent_without_retiring_shared_vote():
    from memos.project_memory.decision_select import inline_instructions

    examples = _status_examples(inline_instructions())
    assert {
        "actions": [{"id": "d3", "action": "join", "target_id": "d0"}],
    } in examples
    assert "personal withdrawal" in decision_prompts.RESOLUTION_RETRY


def test_duplicate_ruling_example_targets_only_the_affected_parents():
    from memos.project_memory.decision_select import inline_instructions
    from tests.project_memory.test_decision_status import event

    examples = _status_examples(inline_instructions())
    example = next(item for item in examples if "target_ids" in item["actions"][0])
    assert example == {"actions": [{"id": "d3", "action": "overwrite", "target_ids": ["d0", "d1"]}]}
    hub = Mock()
    hub.write.return_value = example
    result = decision_status.judge_batch(
        hub,
        [event("d0", 1), event("d1", 2), event("d2", 3)],
        [event("d3", 4)],
        history_matches={"d3": [{"id": k, "pending": True} for k in ["d0", "d1", "d2"]]},
        isolate_actions=True,
    )
    assert result["d3"]["status"] == decision_status.ACTIVE
    assert result["d0"]["target_id"] == result["d1"]["target_id"] == "d3"
    assert "d2" not in result
    hub.write.assert_called_once()


def test_late_example_keeps_newer_rule_without_explicit_status_instructions():
    from tests.project_memory.test_decision_status import event

    prompt = decision_prompts.status_prompt(screened=False, partial=False, late=True)
    example = _status_examples(prompt)[-1]
    (action,) = example["actions"]
    assert action["action"] == "overwrite" and action["target_id"] == "d0"
    hub = Mock()
    hub.write.return_value = example
    result = decision_status.judge_batch(hub, [event("d0", 3)], [event("d1", 2)])
    assert "d0" not in result
    assert result["d1"]["status"] == decision_status.ARCHIVED
    assert result["d1"]["target_id"] == "d0"
    hub.write.assert_called_once()


def _clause_window(*answers):
    from memos.project_memory.extract.episode import _kind
    from memos.project_memory.judge import ModelHub
    from tests.project_memory.test_add_extraction import row

    llm = Mock()
    llm.generate.side_effect = [json.dumps(answer) for answer in answers]
    hub = ModelHub(llm, jev={})
    writer = Mock(wraps=hub)
    text = "Always require approval. Always archive reports."
    result = _kind(
        writer,
        "decision",
        {"episode": [{"id": "m", "role": "user", "content": text}]},
        {
            "episode": {"id": "e"},
            "messages": [row("m", "user", text)],
            "previous_messages": [],
            "anchors": [],
        },
    )
    return result, [call.args[2] for call in writer.write.call_args_list]


def _clause_answer(*ids, intent="decision"):
    rules = []
    for cid in ids:
        text = "Always require approval." if cid == 1 else "Always archive reports."
        rule = {"quote": text, "content": text}
        if cid is not None:
            rule["clause_id"] = cid
        rules.append(rule)
    return {
        "clauses": [{"id": i, "message_id": "m", "intent": intent} for i in (1, 2)],
        "drafts": [{"kind": "decision", "message_id": "m", "rules": rules}],
    }


@pytest.mark.parametrize(
    "reason", ["bad_id", "unlinked", "duplicate", "other_message", "unknown_intent"]
)
def test_clause_retry_only_when_no_decision_survives(reason):
    bad = _clause_answer({"bad_id": None, "unlinked": 99}.get(reason, 2))
    clause = bad["clauses"][1]
    if reason == "duplicate":
        bad["clauses"].append(clause.copy())
    elif reason == "other_message":
        clause["message_id"] = "elsewhere"
    elif reason == "unknown_intent":
        clause["intent"] = "unknown"

    (drafts, notes, dropped), calls = _clause_window(bad, _clause_answer(2))
    assert len(calls) == 2
    assert calls[1]["validation_errors"]["drafts"] == [
        {"reason": "clause_" + reason, "message_id": "m"}
    ]
    assert [d["content"] for d in drafts] == ["Always archive reports."]
    assert not notes and not dropped


def test_clause_retry_shares_schema_budget():
    (drafts, notes, dropped), calls = _clause_window(
        _clause_answer(99), {"drafts": None}, _clause_answer(2)
    )
    assert len(calls) == 3
    assert "schema" in calls[-1]["validation_errors"]
    assert len(drafts) == 1 and not notes and not dropped


@pytest.mark.parametrize(
    "answer",
    [{"drafts": []}, _clause_answer(1, intent="execution"), _clause_answer(2, intent="other")],
)
def test_no_clause_retry_for_empty_or_non_decision(answer):
    result, calls = _clause_window(answer)
    assert len(calls) == 1
    assert result == ([], [], 0)


@pytest.mark.parametrize("prefix", [[], [_clause_answer(99)]])
def test_partial_clause_success_stops_without_merging(prefix):
    (drafts, notes, dropped), calls = _clause_window(*prefix, _clause_answer(1, None))
    assert len(calls) == len(prefix) + 1
    assert [d["content"] for d in drafts] == ["Always require approval."]
    assert dropped == 1 and [n["reason"] for n in notes] == ["clause_bad_id"]


def test_clause_retry_accepts_corrected_execution():
    result, calls = _clause_window(_clause_answer(None), _clause_answer(2, intent="execution"))
    assert len(calls) == 2
    assert result == ([], [], 0)


def test_clause_retry_counts_attempts_for_pending_quote():
    corrected = _clause_answer(1)
    corrected["drafts"][0]["rules"][0]["content"] = "Always require approval from team XYZ-987."
    (drafts, notes, dropped), calls = _clause_window(_clause_answer(None), corrected)
    assert len(calls) == 2 and len(drafts) == 1 and not dropped
    assert notes[0]["reason"] == "decision_quote_pending"
    assert notes[0]["draft_id"] == drafts[0]["draft_id"]
    assert notes[0]["extraction_attempts"] == 2


def test_clause_retry_exhaustion_records_final_drops_only():
    bad = _clause_answer(None, 99)
    (drafts, notes, dropped), calls = _clause_window(bad, bad, bad)
    assert len(calls) == 3 and not drafts
    assert dropped == 2
    assert [n["reason"] for n in notes] == ["clause_bad_id", "clause_unlinked"]


def test_linked_rule_must_pass_evidence_checks_to_stop_retry():
    bad = _clause_answer(1, None)
    bad["drafts"][0]["rules"][0]["quote"] = "No such quote."
    (drafts, notes, dropped), calls = _clause_window(bad, _clause_answer(2))
    assert len(calls) == 2
    feedback = calls[1]["validation_errors"]["drafts"]
    assert {item["reason"] for item in feedback} == {"quote_not_found", "clause_bad_id"}
    assert len(drafts) == 1 and not notes and not dropped


def test_clause_retry_ignores_execution_and_only_reports_broken_link():
    mixed = _clause_answer(1, None)
    mixed["clauses"][0]["intent"] = "execution"
    result, calls = _clause_window(mixed, {"drafts": []})
    assert len(calls) == 2
    assert calls[1]["validation_errors"]["drafts"] == [
        {"reason": "clause_bad_id", "message_id": "m"}
    ]
    assert result == ([], [], 0)
