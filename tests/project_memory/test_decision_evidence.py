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
    assert unsupported["content"] == PAYMENT
    assert not unsupported.get("supporting_sources")


@pytest.mark.parametrize(
    "case", ["absent", "fake", "future", "tool", "later_time", "invented", "unit", "other_session"]
)
def test_numbers_need_verified_citations_without_an_extra_judge(case):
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

    def decide(scope, state, questions):
        assert scope != "episode.content.witnessed.decision"
        return {k: Answer(k, "yes" if k.startswith("statement:") else "no") for k in questions}

    result = extract_episode(
        GateJudge(reply, decide), {"id": "e"}, messages, entry_types=["decision"]
    )
    (draft,) = result["drafts"]
    assert draft["content"] == PAYMENT
    assert not draft.get("supporting_sources")
    assert result["draft_notes"][0]["reason"] == "content_replaced_by_quote"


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
    hub.write.return_value = {"updates": [db.change("d0", 0)]}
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
        "updates": [db.change("d0", 1, "d1"), db.change("d1", 0)],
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
