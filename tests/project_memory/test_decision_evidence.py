"""A final member statement may depend on quoted earlier member statements."""

from datetime import timedelta
from unittest.mock import Mock

import pytest

from memos.project_memory.add_commit import DraftWitnessError
from memos.project_memory.add_extraction import extract_episode
from memos.project_memory.add_merge import VersionConflictError, prepare_merge
from memos.project_memory.add_store import json_value
from memos.project_memory.judge import Answer
from tests.project_memory import test_decision_status as db
from tests.project_memory.helpers import insert_message
from tests.project_memory.test_add_extraction import GateJudge, Writer, row


setup = db.setup
DEFAULT = "所有 API 超时时间统一为 30 秒。"
PAYMENT = "支付 API 超时时间改为 60 秒。"
MERGED = "Payment APIs time out after 60 seconds. Other APIs time out after 30 seconds."
CONTEXT = {"message_id": "m1", "quote": DEFAULT}


@pytest.fixture(autouse=True)
def enable(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_MODE", "all")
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


@pytest.mark.parametrize("verdict", ["yes", "no", "unsure", None])
def test_statement_gate_sees_the_original_draft_and_citations_without_numeric_fallback(verdict):
    original = "所有 API 超时半分钟。"
    reply = output(context=[{"message_id": "m1", "quote": original}])

    def decide(scope, state, questions):
        if scope != "episode.gate.decision":
            return {}
        (candidate,) = state["drafts"]
        assert candidate["content"] == MERGED and candidate["quote"] == PAYMENT
        assert [s["quote"] for s in candidate["supporting_sources"]] == [original]
        if verdict is None:
            return {}
        return {k: Answer(k, verdict if k.startswith("statement:") else "no") for k in questions}

    hub = GateJudge(reply, decide)
    result = extract_episode(
        hub,
        {"id": "e"},
        [row("m1", "user", original), row("m2", "user", PAYMENT)],
        entry_types=["decision"],
    )
    scopes = [scope for scope, _, _ in hub.asked]
    assert scopes.count("episode.gate.decision") == 1
    assert "episode.content.witnessed.decision" not in scopes
    assert [d["content"] for d in result["drafts"]] == ([MERGED] if verdict == "yes" else [])
    assert not any(n["reason"] == "content_replaced_by_quote" for n in result["draft_notes"])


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
    (candidate,) = [s["drafts"][0] for scope, s, _ in hub.asked if scope == "episode.gate.decision"]
    assert candidate["content"] == content == result["drafts"][0]["content"]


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
    merged, unsupported = result["drafts"]
    assert merged["content"] == content
    assert [s["message_id"] for s in merged["supporting_sources"]] == ["m1", "upload"]
    assert unsupported["content"] == MERGED
    assert not unsupported.get("supporting_sources")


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
    (draft,) = [s["drafts"][0] for scope, s, _ in hub.asked if scope == "episode.gate.decision"]
    assert draft["content"] == rule["content"] and draft["quote"] == PAYMENT
    quotes = [s["quote"] for s in draft.get("supporting_sources", [])]
    assert quotes == ([DEFAULT] if case in {"invented", "unit"} else [])
    assert not result["drafts"]
    assert [n["reason"] for n in result["draft_notes"]] == ["not_a_decision_statement"]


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
        ("1/10 and 2/90", "1/90"),
        ("1:10 and 2:90", "1:90"),
        ("10.0.0.1 and 10.0.1.9", "10.0.0.9"),
        ("2027-03-01 and 2027-04-09", "2027-03-09"),
        ("2027年3月1日 and 2027年4月9日", "2027年3月9日"),
        ("prefix /30", "prefix /90"),
    ],
)
def test_statement_decides_value_fidelity_without_rewriting_the_draft(original, changed):
    quote = f"Use {original}."
    reply = output(f"Use {changed}.", context=[])
    reply["drafts"][0]["rules"][0]["quote"] = quote

    def reject(scope, state, questions):
        assert scope != "episode.content.witnessed.decision"
        return {k: Answer(k, "no") for k in questions}

    hub = GateJudge(reply, reject)
    result = extract_episode(hub, {"id": "e"}, [row("m2", "user", quote)], entry_types=["decision"])
    (candidate,) = [s["drafts"][0] for scope, s, _ in hub.asked if scope == "episode.gate.decision"]
    assert candidate["content"] == f"Use {changed}." and candidate["quote"] == quote
    assert result["drafts"] == []
    assert [n["reason"] for n in result["draft_notes"]] == ["not_a_decision_statement"]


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
    (gate,) = [s["drafts"][0] for scope, s, _ in hub.asked if scope == "episode.gate.decision"]
    assert gate["agent_quotes"] == [proposal] + (["Keep the retry policy."] if with_current else [])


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
        Writer({"episode_summary": "Timeout", "drafts": [rule]}),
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
        assert draft["content"] == DEFAULT and not draft["agent_citations"]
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

    def decide(scope, state, questions):
        if scope == "episode.gate.decision":
            (candidate,) = state["drafts"]
            assert not candidate["agent_quotes"]
            assert candidate["content"] == MERGED.replace("30", "90")
            assert [s["quote"] for s in candidate["supporting_sources"]] == [DEFAULT]
        return {k: Answer(k, "no") for k in questions}

    hub = GateJudge(extracted, decide)
    result = extract_episode(hub, {"id": "e"}, messages, entry_types=["decision"])
    assert not result["drafts"]
    assert [n["reason"] for n in result["draft_notes"]] == ["not_a_decision_statement"]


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

    def decide(scope, state, questions):
        assert scope != "episode.content.witnessed.decision"
        if scope == "episode.gate.decision":
            (candidate,) = state["drafts"]
            assert candidate["agent_quotes"] == [PAYMENT]
            assert candidate["content"] == rule["content"]
        return {
            k: Answer(k, "yes" if k.startswith("statement:") and seconds == 60 else "no")
            for k in questions
        }

    hub = GateJudge({"episode_summary": "Timeout", "drafts": [rule]}, decide)
    result = extract_episode(
        hub,
        {"id": "e", "previous_episode_id": "old"},
        [acceptance, reply] if prior_episode else [proposal, acceptance, reply],
        previous_messages=[proposal] if prior_episode else [],
        entry_types=["decision"],
    )
    if seconds == 90:
        assert [n["reason"] for n in result["draft_notes"]] == ["not_a_decision_statement"]
        assert not result["drafts"]
        return
    (draft,) = result["drafts"]
    assert draft["content"] == rule["content"] and draft["quote"] == "同意。"
    assert [item["ref"]["message_id"] for item in draft["evidence"]] == ["yes", "offer"]
    (gate,) = [s["drafts"][0] for scope, s, _ in hub.asked if scope == "episode.gate.decision"]
    assert gate["agent_quotes"] == [PAYMENT]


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
        Writer({"episode_summary": "Timeout", "drafts": [rule]}),
        {"id": "e"},
        [row("m", "user", DEFAULT), row("a", "assistant", proposal)],
        entry_types=["decision"],
    )["drafts"]
    assert draft["content"] == DEFAULT and not draft["agent_citations"]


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
    hub.write.return_value = {"actions": [db.change("d0", "active")]}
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
    with pytest.raises(VersionConflictError):
        db.commit(setup[0], changes)
