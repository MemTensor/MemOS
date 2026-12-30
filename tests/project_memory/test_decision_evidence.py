"""A final member statement may depend on quoted earlier member statements."""

from datetime import timedelta
from unittest.mock import Mock

import pytest

from memos.project_memory.add_commit import DraftWitnessError
from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.add_merge import StaleSnapshot, prepare_merge
from memos.project_memory.add_store import json_value
from memos.project_memory.decision_status import _collect, _statement, judge_batch
from memos.project_memory.judge import Answer
from tests.project_memory import test_decision_status as db
from tests.project_memory.helpers import insert_message
from tests.project_memory.test_add_extraction import GateJudge, Writer, row


setup = db.setup
DEFAULT = "所有 API 超时时间统一为 30 秒。"
REWRITTEN = "全部 API 的超时统一设置为 30 秒。"
PAYMENT = "支付 API 超时时间改为 60 秒。"
MERGED = "Payment APIs time out after 60 seconds. Other APIs time out after 30 seconds."
CONTEXT = {"message_id": "m1", "quote": DEFAULT}


def _status_input(draft: dict) -> dict:
    assignment = {"topicless": True, "episodes": [{"id": "e", "drafts": [draft]}]}
    (candidate,) = _collect("space", [assignment]).values()
    statement = _statement(candidate)
    hub = Mock()
    hub.write.return_value = {
        "actions": [
            {
                "id": "d0",
                "action": "active",
                "write_type": "create",
                "target_id": None,
                "reason": "Agreed.",
            }
        ]
    }
    judge_batch(hub, [], [dict(statement, id="d0")])
    hub.write.assert_called_once()
    return hub.write.call_args.args[2]["new_decisions"][0]


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "0")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "false")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "true")


def output(content=MERGED, context=None):
    rule = {
        "quote": PAYMENT,
        "content": content,
        "context": context if context is not None else [CONTEXT],
    }
    return {
        "episode_summary": "API timeouts",
        "drafts": [{"kind": "decision", "message_id": "m2", "rules": [rule]}],
    }


def test_statement_keeps_verified_context_without_a_second_model_call():
    original = "所有 API 超时半分钟。"
    hub = GateJudge(output(context=[{"message_id": "m1", "quote": original}]), lambda *_: {})
    result = extract_episode(
        hub,
        {"id": "e"},
        [row("m1", "user", original), row("m2", "user", PAYMENT)],
        entry_types=["decision"],
    )
    assert all(scope == "episode.chatter" for scope, *_ in hub.asked)
    (draft,) = result["drafts"]
    assert draft["content"] == MERGED and draft["quote"] == PAYMENT
    assert [s["quote"] for s in draft["supporting_sources"]] == [original]


@pytest.mark.parametrize("already_required", [False, True])
@pytest.mark.parametrize("extra", ["季度报告单独归档。", "季度报告单独归档，财务复核。"])
def test_direct_rule_cannot_copy_an_extra_clause_from_the_agent(already_required, extra):
    rule = "周报每周五发布。" + (extra if already_required else "")
    content = "周报定于周五发布。" + extra
    draft = {"kind": "decision", "message_id": "ask", "quote": rule, "content": content}
    writer = Writer(
        {"episode_summary": "报告要求", "drafts": [draft]}, decision_rewrite="周报固定在周五发布。"
    )
    (kept,) = extract_episode(
        writer,
        {"id": "e"},
        [
            row("ask", "user", rule),
            row("reply", "assistant", "已排期。" + extra.replace("财务复核", "财务负责复核")),
        ],
        entry_types=["decision"],
    )["drafts"]
    assert kept["content"] == (content if already_required else "周报固定在周五发布。")
    assert len(writer.inputs("episode.extract.decision")) == 1


def test_follow_up_question_does_not_discard_an_independent_member_rule():
    rule = "低于底线的优惠券一律排除。"
    message = rule + "上线前怎么验收？"
    draft = {
        "kind": "decision",
        "message_id": "ask",
        "quote": rule,
        "content": "低于底线 300 元的优惠券一律排除。",
    }
    writer = Writer(
        {"episode_summary": "优惠券条件", "drafts": [draft]},
        decision_rewrite="排除低于底线的优惠券。",
    )
    result = extract_episode(
        writer,
        {"id": "e"},
        [row("ask", "user", message), row("reply", "assistant", "按 300 元验收。")],
        entry_types=["decision"],
    )
    (kept,) = result["drafts"]
    assert kept["quote"] == rule
    assert kept["content"] == "排除低于底线的优惠券。"
    assert _status_input(kept)["source_message"] == message
    assert len(writer.inputs("episode.extract.decision")) == 1


def test_statement_sees_a_value_beyond_the_first_400_characters():
    endpoints = ", ".join(f"service-{i}" for i in range(40))
    quote = f"Set the timeout for {endpoints} to half a minute."
    content = f"Set the timeout for {endpoints} to 30 seconds."
    assert content.index("30 seconds") > 400
    reply = output(content, context=[])
    reply["drafts"][0]["rules"][0]["quote"] = quote

    def approve(scope, state, questions):
        return {k: Answer(k, "yes" if k.startswith("statement:") else "no") for k in questions}

    hub = GateJudge(reply, approve)
    result = extract_episode(hub, {"id": "e"}, [row("m2", "user", quote)], entry_types=["decision"])
    assert all(scope == "episode.chatter" for scope, *_ in hub.asked)
    assert content == result["drafts"][0]["content"]


def test_prior_member_supports_value_without_taking_ownership():
    prior = row("m1", "user", DEFAULT, task="first", role_id="alice", role_name="Alice")
    final = row(
        "m2",
        "user",
        PAYMENT,
        task="second",
        role_id="bob",
        role_name="Bob",
        chat_time="2026-11-19T09:01:00+08:00",
    )
    episode = {"id": "e2", "previous_episode_id": "e1", "conversation_id": "session"}
    writer = Writer(output(context=[CONTEXT, CONTEXT]))
    result = extract_episode(
        writer, episode, [final], previous_messages=[prior], entry_types=["decision"]
    )
    (draft,) = result["drafts"]
    assert draft["authors"] == ["bob"] and draft["origin_task_id"] == "second"
    assert draft["content"] == MERGED and draft["quote"] == PAYMENT
    assert draft["chat_time"] == final["chat_time"]
    assert [r["message_id"] for r in draft["authorizing_evidence_refs"]] == ["m2"]
    (support,) = draft["supporting_sources"]
    assert support["message_id"] == "m1" and support["episode_id"] == "e1"
    assert support["user_ids"] == ["alice"] and support["author_name"] == "Alice"
    assert support["quote"] == DEFAULT


@pytest.mark.parametrize("verified_first", [True, False])
@pytest.mark.parametrize("regenerate", [True, False])
def test_duplicate_rule_keeps_verified_member_evidence(verified_first, regenerate):
    content = "支付 API 的超时时间为 60 秒。" if regenerate else MERGED
    reply = output(content)
    rules = reply["drafts"][0]["rules"]
    rules.append({"quote": PAYMENT, "content": "支付 API 超时 600 秒。" if regenerate else content})
    if not verified_first:
        rules.reverse()
    hub = Writer(reply, decision_rewrite=content if regenerate else None)
    result = extract_episode(
        hub,
        {"id": "e"},
        [row("m1", "user", DEFAULT, turn_id="m1"), row("m2", "user", PAYMENT, turn_id="m2")],
        entry_types=["decision"],
    )

    (kept,) = result["drafts"]
    assert kept["content"] == content
    assert [s["quote"] for s in kept["supporting_sources"]] == [DEFAULT]
    assert len(hub.inputs("episode.review.decision")) == int(regenerate)
    assert result["dropped_drafts"] == 1
    if not regenerate:
        assert not result["draft_notes"]


def test_each_rule_uses_only_its_own_supporting_spans():
    upload = "上传 API 超时时间为 500 毫秒。"
    first = row("m1", "user", DEFAULT, turn_id="m1")
    second = row("upload", "user", upload, turn_id="upload")
    final = row("m2", "user", PAYMENT, turn_id="m2")
    content = "Payment APIs use 60 seconds, upload APIs 500 ms and other APIs 30 seconds."
    reply = output(content, [CONTEXT, {"message_id": "upload", "quote": upload}])
    reply["drafts"][0]["rules"].append({"quote": PAYMENT, "content": MERGED})
    result = extract_episode(
        Writer(reply), {"id": "e"}, [first, second, final], entry_types=["decision"]
    )
    (merged,) = result["drafts"]
    assert merged["content"] == content
    assert [s["message_id"] for s in merged["supporting_sources"]] == ["m1", "upload"]
    assert result["dropped_drafts"] == 1


@pytest.mark.parametrize(
    "case", ["absent", "fake", "future", "tool", "later_time", "invented", "unit", "other_session"]
)
def test_statement_sees_only_verified_member_citations(case):
    first = row("m1", "tool" if case == "tool" else "user", DEFAULT, turn_id="m1")
    final = row("m2", "user", PAYMENT, turn_id="m2")
    messages = [first, final]
    reply = output()
    rule = reply["drafts"][0]["rules"][0]
    if case == "absent":
        rule.pop("context")
    if case == "fake":
        rule["context"] = [{"message_id": "m1", "quote": "Defaults are 30 seconds."}]
    if case == "future":
        messages.reverse()
    if case == "later_time":
        first["chat_time"] = "2026-11-20T09:00:00+08:00"
    if case == "other_session":
        first["conversation_key"] = "another"
        final["conversation_key"] = "current"
    if case == "invented":
        first["content"] += "另一个项目使用 90 秒。"
        rule["content"] = MERGED.replace("30", "90")
    if case == "unit":
        rule["content"] = MERGED.replace("30 seconds", "30 minutes")

    def reject(scope, state, questions):
        assert scope != "episode.content.witnessed.decision"
        return {k: Answer(k, "no") for k in questions}

    hub = GateJudge(reply, reject)
    result = extract_episode(hub, {"id": "e"}, messages, entry_types=["decision"])
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "decision_review_failed"
    assert all(scope == "episode.chatter" for scope, *_ in hub.asked)


@pytest.mark.parametrize(
    ("original", "changed"),
    [
        ("2027/03/01", "2027/03/09"),
        ("10.0.0.1", "10.0.0.9"),
        ("1/10", "1/90"),
        ("10 MB", "10 Mb"),
        ("10 Mb", "10 MB"),
        ("8 MiB", "8 Mib"),
        ("10 MBps", "10 Mbps"),
        ("123456789012345678901234567891", "123456789012345678901234567892"),
        ("30 seconds", "30 minutes"),
        ("30 seconds", "90 seconds"),
        ("the default timeout", "90 seconds"),
        ("半分钟", "90 seconds"),
        ("1/10 and 2/90", "1/90"),
        ("1:10 and 2:90", "1:90"),
        ("10.0.0.1 and 10.0.1.9", "10.0.0.9"),
        ("2027-03-01 and 2027-04-09", "2027-03-09"),
        ("2027年3月1日 and 2027年4月9日", "2027年3月9日"),
        ("prefix /30", "prefix /90"),
    ],
)
def test_changed_compound_values_are_omitted_after_failed_regeneration(original, changed):
    quote = f"Use {original}."
    reply = output(f"Use {changed}.", context=[])
    reply["drafts"][0]["rules"][0]["quote"] = quote

    def reject(scope, state, questions):
        assert scope != "episode.content.witnessed.decision"
        return {k: Answer(k, "no") for k in questions}

    hub = GateJudge(reply, reject)
    result = extract_episode(hub, {"id": "e"}, [row("m2", "user", quote)], entry_types=["decision"])
    assert not result["drafts"]
    assert result["draft_notes"][0]["reason"] == "decision_review_failed"
    assert len(hub.inputs("episode.review.decision")) == 2


@pytest.mark.parametrize(
    ("original", "restated"),
    [
        ("2027年3月1日", "2027-03-01"),
        ("2027/03/01", "2027年3月1日"),
        ("10.0.0.1", "10.0.0.1"),
        ("1/10", "1/10"),
        ("10 MB", "10MB"),
        ("500 毫秒", "500ms"),
    ],
)
def test_supported_values_keep_both_member_sources(original, restated):
    first = row("m1", "user", f"Use {original}.", turn_id="m1")
    final = row("m2", "user", "Include payment APIs.", turn_id="m2")
    content = f"Use {restated} for all APIs including payment."
    reply = output(content, context=[{"message_id": "m1", "quote": first["content"]}])
    reply["drafts"][0]["rules"][0]["quote"] = final["content"]
    result = extract_episode(Writer(reply), {"id": "e"}, [first, final], entry_types=["decision"])
    (draft,) = result["drafts"]
    assert draft["content"] == content
    assert [s["message_id"] for s in draft["supporting_sources"]] == ["m1"]


@pytest.mark.parametrize("with_current", [False, True])
@pytest.mark.parametrize(
    "proposal", [PAYMENT, "All endpoints except payments use the default. " * 10 + PAYMENT]
)
def test_adoption_gate_sees_verified_proposal_and_explicit_citations_once(with_current, proposal):
    prior = row("a", "assistant", proposal, task="old")
    cited = {"message_id": "a", "quote": proposal}
    final = row("m2", "user", "Agreed. Adopt that proposal.", chat_time="2026-11-19T09:01:00+08:00")
    rule = {
        "kind": "decision",
        "message_id": "m2",
        "content": PAYMENT,
        "quote": final["content"],
        "origin": "adopted",
        "context": [cited, cited, {"message_id": "a", "quote": "Invented proposal"}],
    }
    messages = [final]
    if with_current:
        messages.insert(0, row("b", "assistant", "Keep the retry policy."))
        rule["agent_citations"] = [{"message_id": "b", "quote": "Keep the retry policy."}]

    def decide(scope, state, questions):
        return {k: Answer(k, "yes" if k.startswith("statement:") else "no") for k in questions}

    hub = GateJudge({"episode_summary": "Timeout", "drafts": [rule]}, decide)
    result = extract_episode(
        hub,
        {"id": "e", "previous_episode_id": "old"},
        messages,
        previous_messages=[prior],
        entry_types=["decision"],
    )
    (draft,) = result["drafts"]
    assert [ref["message_id"] for ref in draft["authorizing_evidence_refs"]] == ["m2"]
    assert [item["quote"] for item in draft["evidence"][1:]] == [proposal] + (
        ["Keep the retry policy."] if with_current else []
    )
    statement = _status_input(draft)
    assert statement["origin"] == "adopted"
    assert statement["quote"] == final["content"]
    assert statement["adopted_proposals"] == [proposal] + (
        ["Keep the retry policy."] if with_current else []
    )
    assert all(scope == "episode.chatter" for scope, *_ in hub.asked)


@pytest.mark.parametrize("field", ["context", "agent_citations"])
def test_direct_rule_cannot_inherit_an_unaccepted_agent_suggestion(field):
    proposal = "只有支付 API 超时 30 秒。"
    messages = [
        row("q1", "user", "超时怎么设？", turn_id="t1"),
        row("a1", "assistant", proposal, turn_id="t1"),
        row("q2", "user", DEFAULT, turn_id="t2"),
        row("a2", "assistant", "已修改。另外建议启用重试。", turn_id="t2"),
        row("q3", "user", "现在怎么样了？", turn_id="t3"),
        row("a3", "assistant", "已验证。", turn_id="t3"),
    ]
    rule = {
        "kind": "decision",
        "message_id": "q2",
        "quote": DEFAULT,
        "content": proposal,
        field: [{"message_id": "a1", "quote": proposal}],
    }
    writer = Writer({"episode_summary": "Timeout", "drafts": [rule]}, decision_rewrite=REWRITTEN)
    (draft,) = extract_episode(writer, {"id": "e"}, messages, entry_types=["decision"])["drafts"]
    (request,) = writer.inputs("episode.extract.decision")
    assert [m["id"] for m in request["episode"]] == [m["message_id"] for m in messages]
    assert draft["content"] == REWRITTEN
    assert not draft["agent_citations"] and not draft["context_refs"]
    assert draft["authorizing_evidence_refs"] == draft["source_refs"]
    statement = _status_input(draft)
    assert statement["origin"] == "member" and "adopted_proposals" not in statement


@pytest.mark.parametrize(
    "case", ["earlier", "future", "seq", "chat", "accepted", "other", "mixed", "member"]
)
def test_agent_citations_cannot_authorize_future_proposals(case):
    now = "2026-11-19T09:00:00+08:00"
    later = "2026-11-19T09:01:00+08:00"
    proposal = row("a", "assistant", PAYMENT, message_seq=1, accept_time=now)
    final = row(
        "m", "user", DEFAULT if case == "member" else "同意。", message_seq=2, accept_time=now
    )
    messages = [proposal, final]
    citations = [{"message_id": "a", "quote": PAYMENT}]
    if case in {"future", "member"}:
        messages.reverse()
        proposal["message_seq"] = 3
    if case == "seq":
        proposal["message_seq"] = 2
    if case == "chat":
        proposal["chat_time"] = later
    if case == "accepted":
        proposal["accept_time"] = later
    if case == "other":
        proposal["conversation_key"] = "different"
    if case == "mixed":
        messages.append(row("b", "assistant", "改成 90 秒。", message_seq=3))
        citations.append({"message_id": "b", "quote": "改成 90 秒。"})
    rule = {
        "kind": "decision",
        "message_id": "m",
        "quote": final["content"],
        "content": PAYMENT,
        "origin": "member" if case == "member" else "adopted",
        "agent_citations": citations,
    }
    result = extract_episode(
        Writer({"episode_summary": "Timeout", "drafts": [rule]}, decision_rewrite=REWRITTEN),
        {"id": "e"},
        messages,
        entry_types=["decision"],
    )
    if case in {"earlier", "mixed"}:
        (draft,) = result["drafts"]
        assert draft["content"] == PAYMENT
        assert [c["ref"]["message_id"] for c in draft["agent_citations"]] == ["a"]
    elif case == "member":
        (draft,) = result["drafts"]
        assert draft["content"] == REWRITTEN and not draft["agent_citations"]
    else:
        assert not result["drafts"]


@pytest.mark.parametrize(
    "reply, citation",
    [
        (MERGED, MERGED),
        ("所有 API 改成 90 秒。", "所有 API 改成 90 秒。"),
        ("已记录。", "改成 90 秒。"),
    ],
)
def test_late_citation_keeps_both_member_sources(reply, citation):
    messages = [
        row("m1", "user", DEFAULT, message_seq=1),
        row("m2", "user", PAYMENT, message_seq=2),
        row("late", "assistant", reply, message_seq=3),
    ]
    extracted = output()
    rule = extracted["drafts"][0]["rules"][0]
    rule["agent_citations"] = [{"message_id": "late", "quote": citation}]
    (draft,) = extract_episode(Writer(extracted), {"id": "e"}, messages, entry_types=["decision"])[
        "drafts"
    ]
    assert draft["content"] == MERGED and draft["quote"] == PAYMENT
    assert [s["message_id"] for s in draft["supporting_sources"]] == ["m1"]
    assert not draft["agent_citations"]
    assert all(item["ref"]["message_id"] != "late" for item in draft["evidence"])


def test_late_citation_cannot_supply_a_value_missing_from_member_sources():
    messages = [
        row("m1", "user", DEFAULT),
        row("m2", "user", PAYMENT),
        row("late", "assistant", "所有 API 改成 90 秒。"),
    ]
    extracted = output(content=MERGED.replace("30", "90"))
    extracted["drafts"][0]["rules"][0]["agent_citations"] = [
        {"message_id": "late", "quote": messages[-1]["content"]}
    ]

    result = extract_episode(Writer(extracted), {"id": "e"}, messages, entry_types=["decision"])
    assert not result["drafts"]
    assert "90 seconds" in result["draft_notes"][0]["unwitnessed"]


@pytest.mark.parametrize("prior_episode", [False, True])
@pytest.mark.parametrize("seconds", [60, 90])
def test_late_citation_allows_supported_adoption_paraphrases_only(prior_episode, seconds):
    proposal = row("offer", "assistant", PAYMENT, message_seq=1)
    acceptance = row("yes", "user", "同意。", message_seq=2)
    reply = row("late", "assistant", f"支付超时设为 {seconds} 秒。", message_seq=3)
    cited = {"message_id": "offer", "quote": PAYMENT}
    rule = {
        "kind": "decision",
        "message_id": "yes",
        "quote": acceptance["content"],
        "content": f"Set payment API timeouts to {seconds} seconds.",
        "origin": "adopted",
        "agent_citations": [{"message_id": "late", "quote": reply["content"]}],
    }
    if prior_episode:
        rule["context"] = [cited]
    else:
        rule["agent_citations"].append(cited)

    hub = GateJudge({"episode_summary": "Timeout", "drafts": [rule]}, lambda *_: {})
    result = extract_episode(
        hub,
        {"id": "e", "previous_episode_id": "old"},
        [acceptance, reply] if prior_episode else [proposal, acceptance, reply],
        previous_messages=[proposal] if prior_episode else [],
        entry_types=["decision"],
    )
    if seconds == 90:
        assert result["draft_notes"][0]["reason"] == "unsupported_adopted_content"
        assert not result["drafts"]
        return
    (draft,) = result["drafts"]
    assert draft["content"] == rule["content"] and draft["quote"] == "同意。"
    assert [item["ref"]["message_id"] for item in draft["evidence"]] == ["yes", "offer"]
    assert _status_input(draft)["adopted_proposals"] == [PAYMENT]
    assert all(scope == "episode.chatter" for scope, *_ in hub.asked)


def test_late_citation_cannot_supply_an_unapproved_path_even_if_judge_says_yes():
    earlier = "Write reports to exports/monthly."
    later = "Write reports to exports/private."
    messages = [
        row("offer", "assistant", earlier),
        row("yes", "user", "Agreed."),
        row("late", "assistant", later),
    ]
    rule = {
        "kind": "decision",
        "message_id": "yes",
        "quote": "Agreed.",
        "content": later,
        "origin": "adopted",
        "agent_citations": [
            {"message_id": "offer", "quote": earlier},
            {"message_id": "late", "quote": later},
        ],
    }

    def decide(scope, state, questions):
        return {
            k: Answer(k, "yes" if k == "faithful" or k.startswith("statement:") else "no")
            for k in questions
        }

    hub = GateJudge({"episode_summary": "Reports", "drafts": [rule]}, decide)
    result = extract_episode(hub, {"id": "e"}, messages, entry_types=["decision"])
    assert not result["drafts"]


def test_later_reply_cannot_reassign_the_members_value_to_a_new_scope():
    proposal = "只有支付 API 超时 30 秒。"
    rule = {
        "kind": "decision",
        "message_id": "m",
        "quote": DEFAULT,
        "content": proposal,
        "origin": "member",
        "agent_citations": [{"message_id": "a", "quote": proposal}],
    }
    (draft,) = extract_episode(
        Writer({"episode_summary": "Timeout", "drafts": [rule]}, decision_rewrite=REWRITTEN),
        {"id": "e"},
        [row("m", "user", DEFAULT), row("a", "assistant", proposal)],
        entry_types=["decision"],
    )["drafts"]
    assert draft["content"] == REWRITTEN and not draft["agent_citations"]


def test_shared_quote_keeps_distinct_decisions_and_deduplicates_replays():
    text = "Set read timeout to 30 seconds and write timeout to 60 seconds."
    read = {"content": "Read timeout is 30 seconds.", "quote": text}
    write = {"content": "Write timeout is 60 seconds.", "quote": text}
    reply = output()
    reply["drafts"][0]["rules"] = [read, write, read]
    result = extract_episode(
        Writer(reply), {"id": "e"}, [row("m2", "user", text)], entry_types=["decision"]
    )
    assert [d["content"] for d in result["drafts"]] == [read["content"], write["content"]]


def staged(setup, *, tamper=False):
    store, _, _, tenant, space, _ = setup
    plan = db.stage(store, space, "m1", 1, DEFAULT)
    with store.transaction() as cur:
        insert_message(cur, tenant, "m1", "m2", 2, "user", PAYMENT)
        cur.execute("UPDATE episodes SET message_seq_end=2 WHERE id='m1'")
    ep = store.load_episode("m1")
    drafts = extract_episode(Writer(output()), ep, ep["messages"], entry_types=["decision"])[
        "drafts"
    ]
    if tamper:
        drafts[0]["supporting_sources"][0]["quote"] = "unsupported"
    with store.transaction() as cur:
        cur.execute("UPDATE add_jobs SET drafts=%s WHERE episode_id='m1'", (json_value(drafts),))
    plan["staging_episode"] = store.load_episode("m1")
    hub = Mock()
    hub.write.return_value = {"actions": [dict(db.change("d0", "active"), write_type="create")]}
    changes = prepare_merge(hub, plan, store=store)
    return changes, hub.write.call_args.args[2]["new_decisions"][0]


def test_commit_and_later_partial_replacement_keep_both_sources(setup):
    store, _, _, _, space, _ = setup
    changes, new = staged(setup)
    assert new["quote"] == PAYMENT and new["supporting_sources"][0]["quote"] == DEFAULT
    db.commit(store, changes)
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT * FROM project_entries WHERE entry_type='decision'")
        (saved,) = cur.fetchall()
    sources = saved["extra"]["sources"]
    assert [(s["type"], s["message_id"], s["quote"]) for s in sources] == [
        ("primary", "m2", PAYMENT),
        ("supporting", "m1", DEFAULT),
    ]
    update = "Payment APIs now use a timeout of 45 seconds."
    plan = db.stage(store, space, "update", 3, update)
    plan["staging_episode"]["drafts"][0]["chat_time"] = (
        saved["chat_time"] + timedelta(days=1)
    ).isoformat()
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET drafts=%s WHERE episode_id='update'",
            (json_value(plan["staging_episode"]["drafts"]),),
        )
    hub = Mock()
    hub.write.return_value = {
        "actions": [db.change("d0", "archived", "d1"), db.change("d1", "active")],
        "retained_verified": {"d0": True},
        "partial_replacements": [
            {
                "old_id": "d0",
                "replaced_by": ["d1"],
                "retained": [
                    {
                        "ref": "R1",
                        "content": "Non-payment APIs time out after 30 seconds.",
                        "old_quote": DEFAULT,
                        "change_quotes": [{"id": "d1", "quote": update}],
                    }
                ],
            }
        ],
    }
    hub.judge.return_value = {"d0": Answer("d0", "yes")}
    changes = prepare_merge(hub, plan, store=store)
    (old,) = hub.write.call_args.args[2]["existing_decisions"]
    assert old["supporting_sources"] == new["supporting_sources"]
    db.commit(store, changes)
    with store.transaction(readonly=True) as cur:
        cur.execute("SELECT extra FROM project_entries WHERE extra ? 'retained_from'")
        assert cur.fetchone()["extra"]["sources"] == sources


def test_commit_checks_support_against_its_own_message(setup):
    changes, _ = staged(setup, tamper=True)
    with pytest.raises(DraftWitnessError):
        db.commit(setup[0], changes)


def test_prepared_sources_cannot_change_before_commit(setup):
    changes, _ = staged(setup)
    (decision,) = changes["decision_batch"]["rows"].values()
    decision["extra"]["sources"][1]["message_id"] = "other"
    with pytest.raises(StaleSnapshot):
        db.commit(setup[0], changes)


@pytest.mark.parametrize(
    ("quote", "prior", "content", "keep"),
    [
        ("那个上限改为 60", "", "上限改为 60。", False),
        ("Raise that limit to 80%.", "", "Raise the CPU limit to 80%.", False),
        ("那个上限改为 60", DEFAULT, "所有 API 超时改为 60 秒。", True),
        ("那个上限改为 60", DEFAULT, "所有 API 超时改为 60 分钟。", False),
        ("那个上限改为 60", DEFAULT, "所有 API 超时改为 90 秒。", False),
        ("那个上限改为 60", "上传超时 10 秒，下载超时 20 秒。", "上传超时改为 60 秒。", False),
        ("上传超时上限改为 12。", "", "上传超时上限改为 12。", False),
        ("Set upload timeout to 12.", "", "Upload timeout is 12 seconds.", False),
        ("上传超时上限改为 12。", "上传超时为 3 秒。", "上传超时设为 12 秒。", True),
        ("上传最多重试 3 次。", "", "上传最多重试 3 次。", True),
        ("满足此前商定的条件后才可导出。", "", "审批后才可导出。", False),
        ("Wait for the previously agreed prerequisite.", "", "Wait for approval.", False),
        ("财务审批通过后才可导出。", "", "财务审批通过后才可导出。", True),
        (PAYMENT, "", PAYMENT, True),
    ],
)
def test_reference_edit_requires_grounding(quote, prior, content, keep):
    reply = output(content, context=[{"message_id": "m1", "quote": prior}] if prior else [])
    reply["drafts"][0]["rules"][0]["quote"] = quote
    messages = [row("m1", "user", prior)] if prior else []
    messages.append(row("m2", "user", quote))
    result = extract_episode(Writer(reply), {"id": "e"}, messages, entry_types=["decision"])
    assert [d["content"] for d in result["drafts"]] == ([content] if keep else [])
    if keep and prior:
        assert result["drafts"][0]["supporting_sources"][0]["quote"] == prior


@pytest.mark.parametrize("valid", [True, False])
def test_single_rule_checks_misplaced_context(valid):
    reply = output("所有 API 超时改为 60 秒。")
    group = reply["drafts"][0]
    rule = group["rules"][0]
    rule["quote"] = "那个上限改为 60"
    group["context"] = rule.pop("context")
    if not valid:
        group["context"] = [{"message_id": "m1", "quote": "并不存在的引文"}]
    messages = [row("m1", "user", DEFAULT), row("m2", "user", rule["quote"])]
    result = extract_episode(Writer(reply), {"id": "e"}, messages, entry_types=["decision"])
    if valid:
        assert result["drafts"][0]["supporting_sources"][0]["quote"] == DEFAULT
    else:
        assert not result["drafts"]
