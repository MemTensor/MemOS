import json

from copy import deepcopy
from types import SimpleNamespace

import pytest

from memos.project_memory.add_merge import (
    StaleSnapshot,
    prepare_merge,
    rebase_append_only,
    unfiled_topic_id,
)
from tests.project_memory import test_add_store
from tests.project_memory.helpers import model_hub, plan_new_entries, status_reply


add_store = test_add_store.add_store


class Writer:
    def __init__(self, output=None):
        self.output = output or {}
        self.calls = []

    def write(self, scope, *_args):
        self.calls.append(scope)
        return self.output.get(scope, {})


def plan_for(draft, topic=None):
    topic = topic or {
        "id": "topic",
        "space_id": "space",
        "domain_id": "domain",
        "version": 1,
        "topic_name": "Connection pools",
        "topic_summary": "",
        "topic_description": "",
    }
    episode = {
        "id": "episode",
        "space_id": "space",
        "conversation_id": "session",
        "drafts": [
            {
                "draft_id": "draft",
                "origin": "member",
                "chat_time": "2026-11-19T11:00:00+08:00",
                "authors": ["user"],
                "author_name": "User",
                "quote": "池大小设为 16",
                "source_refs": [
                    {"message_id": "message", "source_path": "/content", "start": 0, "end": 9}
                ],
                **draft,
            }
        ],
    }
    return {
        "episode_id": "episode",
        "space_id": "space",
        "assignments": [{"topic": topic, "episodes": [episode]}],
        "staging": None,
        "staged_updates": [],
        "formation": None,
        "warnings": [],
    }


@pytest.mark.parametrize("action", ["active", "conflict", "archived", "join"])
def test_space_decision_does_not_mutate_the_topic_snapshot(action):
    plan = plan_for({"kind": "decision", "content": "池大小设为 16"})
    old = dict(
        _recalled_rule(),
        chat_time="2026-11-19T01:00:00Z",
        status=0,
        version=1,
        parent_decision_id=None,
    )
    if action == "join":
        old["content"] = "池大小设为 16"
    before = deepcopy(plan)
    writer = model_hub()

    def answer(scope, prompt, inputs):
        assert scope == "dec.status"
        assert inputs["existing_decisions"][0]["content"] == old["content"]
        if action == "archived":
            return {
                "actions": [
                    {"id": "d1", "action": "active", "reason": "updated"},
                    {"id": "d0", "action": "archived", "target_id": "d1", "reason": "changed"},
                ]
            }
        return status_reply(inputs, action)

    writer.write.side_effect = answer
    change = plan_new_entries(plan, writer, history=[old])
    assert plan == before
    assert change["topics"][0]["topic"]["timeline"] == []
    batch = change["decision_batch"]
    (key,) = batch["rows"]
    if action == "join":
        assert batch["joins"] == {key: old["id"]}
        assert change["draft_entries"]["draft"]["entries"] == [old["id"]]
    elif action == "archived":
        assert batch["updates"][old["id"]]["target_id"] == key
        assert batch["updates"][old["id"]]["status"] == 1
        assert batch["updates"][key]["status"] == 0
    else:
        assert batch["updates"][key]["status"] == (2 if action == "conflict" else 0)
        assert old["id"] not in batch["updates"]


def test_merge_carries_the_metadata_written_when_the_episode_attached():
    """stage3 writes summary and description; stage4 merges entries and keeps them as is."""
    plan = plan_for({"kind": "timeline", "content": "池大小设为 16"})
    plan["assignments"][0]["metadata"] = {
        "topic_summary": "连接池大小",
        "topic_description": "连接池调为 16，已发布。",
    }
    writer = Writer()
    change = prepare_merge(writer, plan)
    proposed = change["topics"][0]["topic"]
    assert proposed["topic_summary"] == "连接池大小"
    assert proposed["topic_description"] == "连接池调为 16，已发布。"
    assert writer.calls == []


def test_attached_merge_uses_durable_topic_and_passes_attachment_to_commit():
    plan = plan_for({"kind": "timeline", "content": "Completed the change"})
    marker = {"key": "standalone", "owner": "episode", "created_topic_ids": ["topic"]}
    plan["attachment"] = marker
    row = plan["assignments"][0]
    row["topic"]["topic_summary"] = "Already published"
    row["metadata"] = {"topic_summary": "Rewritten by stage3", "topic_description": "Progress"}

    change = prepare_merge(Writer(), plan)

    assert change["attachment"] == marker
    assert change["created_topic_ids"] == ["topic"]
    # Stage 3 generated the overview of this attachment; stage 4 commits it as is.
    assert change["topics"][0]["topic"]["topic_summary"] == "Rewritten by stage3"
    assert change["topics"][0]["topic"]["topic_description"] == "Progress"
    assert change["topics"][0]["expected_version"] == 1


def test_m05_adds_experience_from_draft_with_evidence():
    draft = {
        "kind": "experience",
        "content": "池大小设为 16",
        "sources": [{"user_ids": ["submitter"]}],
        "card": {"task": "调整池", "apply_steps": "池大小设为 16"},
    }
    writer = Writer()
    change = prepare_merge(writer, plan_for(draft))
    (experience,) = change["topics"][0]["topic"]["experiences"]
    assert experience["card"]["apply_steps"] == "池大小设为 16"
    assert experience["sources"][0]["message_id"] == "message"
    assert experience["sources"][0]["user_ids"] == ["submitter"]
    assert "role_id" not in experience["sources"][0]
    assert experience["user_ids"] == ["user"]
    assert change["kind"] == "append"
    assert not writer.calls
    # The Add write-table document's experiences[] item; nothing derivable is stored.
    assert experience["exp_status"] == "candidate"
    assert not {"status", "archived", "user_id", "session_id"} & set(experience)
    assert experience["sources"][0]["conversation_id"] == "session"


def test_same_conversation_provenance_merges_members_additively():
    data = plan_for({"kind": "timeline", "content": "池大小设为 16"})
    topic = data["assignments"][0]["topic"]
    topic["sources"] = [{"conversation_id": "session", "user_ids": ["earlier"], "agent_id": "cli"}]
    change = prepare_merge(Writer(), data)
    assert change["kind"] == "append"
    (source,) = change["topics"][0]["topic"]["sources"]
    assert source["user_ids"] == ["earlier", "user"]
    concurrent = {
        **topic,
        "version": 2,
        "sources": [{"conversation_id": "session", "user_ids": ["concurrent"]}],
    }
    rebased = rebase_append_only(change, [concurrent])
    (source,) = rebased["topics"][0]["topic"]["sources"]
    assert source["user_ids"] == ["concurrent", "earlier", "user"]


def test_append_rebase_keeps_overview_only_if_its_baseline_matches():
    plan = plan_for({"kind": "timeline", "content": "联调通过"})
    assignment = plan["assignments"][0]
    assignment["metadata"] = {"topic_summary": "优化连接池", "topic_description": "联调通过。"}
    change = prepare_merge(Writer(), plan)
    concurrent = dict(assignment["topic"], version=2)
    rebased = rebase_append_only(change, [concurrent])
    assert rebased["topics"][0]["topic"]["topic_description"] == "联调通过。"
    concurrent["topic_description"] = "已发布。"
    with pytest.raises(StaleSnapshot, match="overview"):
        rebase_append_only(change, [concurrent])


def test_experience_confidence_follows_confirm_and_update():
    """New card 0.5, confirmed from another conversation +0.05, updated with evidence +0.10;
    the update archives the previous version and every member joins author_ids."""
    from memos.project_memory import experience
    from memos.project_memory.types import EXP_VERIFIED, Episode, ExperienceCard, Msg

    class Store:
        def __init__(self):
            self.cards = {}

        def put_experience(self, card, expected_rev=None):
            self.cards[card.id] = card

    def episode(name, user, time):
        return Episode(
            id=name,
            space_id="space",
            conversation_id=f"conversation-{name}",
            messages=[
                Msg(id=f"{name}-u", role="member", text="ask", chat_time=time, user_id=user),
                Msg(id=f"{name}-a", role="agent", text="done", chat_time=time),
            ],
        )

    store = Store()
    first = ExperienceCard(apply_steps="1. 串行执行", signal="test")
    experience.apply(
        store, episode("e1", "user_b", "2026-11-01T10:00:00+08:00"), first, "add", None, None, ""
    )
    assert first.confidence == pytest.approx(0.5)

    again = ExperienceCard(
        apply_steps="1. 串行执行", signal="test", validation="串行执行通过", exp_status=EXP_VERIFIED
    )
    experience.apply(
        store,
        episode("e2", "user_d", "2026-11-02T10:00:00+08:00"),
        again,
        "confirm",
        first,
        None,
        "",
    )
    assert first.confidence == pytest.approx(0.55) and first.exp_status == EXP_VERIFIED
    assert first.validation == "串行执行通过" and first.signal == "test"

    better = ExperienceCard(
        apply_steps="1. 读之前入队",
        exp_status=EXP_VERIFIED,
        signal="review",
        validation="入队后复核通过",
    )
    experience.apply(
        store,
        episode("e3", "user_e", "2026-11-03T10:00:00+08:00"),
        better,
        "update",
        first,
        {"apply_steps": "1. 读之前入队", "validation": better.validation},
        "",
    )
    assert first.confidence == pytest.approx(0.65)
    assert (first.signal, first.validation) == ("review", "入队后复核通过")
    assert first.version == 2 and first.apply_steps == "1. 读之前入队"
    assert set(first.author_ids) == {"user_b", "user_d", "user_e"}
    assert first.time == "2026-11-03T10:00:00+08:00"
    assert len(first.sources) == 3 and len(first.history) == 1
    (archived,) = [c for c in store.cards.values() if c.node_status == "archived"]
    assert archived.merged_into == first.id and archived.apply_steps == "1. 串行执行"
    assert first.history[0]["archived_memory_id"] == archived.id


def test_empty_topic_routes_all_new_decisions_through_one_status_call():
    plan = plan_for({"kind": "decision", "content": "Export CSV."})
    episode = plan["assignments"][0]["episodes"][0]
    episode["drafts"].append(dict(episode["drafts"][0], draft_id="second", content="Export JSON."))
    writer = model_hub()
    writer.write.side_effect = lambda scope, prompt, inputs: status_reply(inputs)
    change = plan_new_entries(plan, writer)
    writer.write.assert_called_once()
    scope, _, inputs = writer.write.call_args.args
    assert scope == "dec.status" and not inputs["existing_decisions"]
    assert {d["content"] for d in inputs["new_decisions"]} == {"Export CSV.", "Export JSON."}
    assert len(change["decision_batch"]["rows"]) == 2


def test_a_new_decision_never_creates_progress():
    plan = plan_for({"kind": "decision", "content": "Export CSV."})

    change = plan_new_entries(plan)

    topic = change["topics"][0]["topic"]
    assert topic["timeline"] == []
    assert len(change["decision_batch"]["rows"]) == 1


def test_a_new_decision_without_timeline_writes_no_progress():
    plan = plan_for({"kind": "decision", "content": "Export CSV."})

    change = plan_new_entries(plan, entry_types={"decision"})

    assert change["topics"][0]["topic"]["timeline"] == []


def test_a_release_is_not_hidden_by_a_decision_with_shared_text():
    plan = plan_for({"kind": "decision", "content": "Export CSV."})
    episode = plan["assignments"][0]["episodes"][0]
    episode["drafts"].append(
        {
            "kind": "timeline",
            "draft_id": "report",
            "content": "导出改用 Export CSV. 已经上线",
            "quote": "导出改用 Export CSV. 已经上线",
            "authors": ["user"],
            "chat_time": "2026-11-19T03:05:00+00:00",
            "source_refs": [
                {"message_id": "reply", "source_path": "/content", "start": 0, "end": 16}
            ],
        }
    )

    change = plan_new_entries(plan)

    topic = change["topics"][0]["topic"]
    (record,) = topic["timeline"]
    assert record["content"] == "导出改用 Export CSV. 已经上线"
    assert change["draft_entries"]["report"]["entries"] == [record["id"]]


def test_an_agent_report_of_other_progress_stays_in_the_timeline():
    plan = plan_for({"kind": "decision", "content": "Export CSV."})
    episode = plan["assignments"][0]["episodes"][0]
    episode["drafts"].append(
        {
            "kind": "timeline",
            "draft_id": "report",
            "content": "README 已更新",
            "quote": "README 已更新",
            "authors": ["user"],
            "chat_time": "2026-11-19T03:05:00+00:00",
            "source_refs": [
                {"message_id": "reply", "source_path": "/content", "start": 0, "end": 9}
            ],
        }
    )

    change = plan_new_entries(plan)

    contents = [row["content"] for row in change["topics"][0]["topic"]["timeline"]]
    assert contents == ["README 已更新"]


def test_an_earlier_agent_restatement_is_not_progress():
    plan = plan_for({"kind": "decision", "content": "Export CSV."})
    episode = plan["assignments"][0]["episodes"][0]
    decision = episode["drafts"][0]
    decision["chat_time"] = "2026-11-19T03:10:00+00:00"
    episode["drafts"].append(
        {
            "kind": "timeline",
            "draft_id": "report",
            "content": "Export CSV.",
            "quote": "Export CSV.",
            "authors": ["user"],
            "chat_time": "2026-11-19T03:00:00+00:00",
            "source_refs": [
                {"message_id": "proposal", "source_path": "/content", "start": 0, "end": 11}
            ],
        }
    )

    change = plan_new_entries(plan)

    assert change["topics"][0]["topic"]["timeline"] == []


def test_experience_rows_in_the_previous_shape_are_still_read():
    from memos.project_memory.merge_experience import _card_from

    episode = {"space_id": "space"}
    legacy = {
        "id": "old",
        "card": {"apply_steps": "p"},
        "status": "verified",
        "archived": True,
        "user_id": "alice",
        "session_id": "conv-1",
        "confidence": 0.6,
    }
    card = _card_from(legacy, episode, "topic")
    assert (card.exp_status, card.node_status, card.user_id, card.session_id) == (
        "verified",
        "archived",
        "alice",
        "conv-1",
    )
    current = {
        "id": "new",
        "card": {"apply_steps": "p"},
        "exp_status": "verified",
        "confidence": 0.05,
        "user_ids": ["bob", "carol"],
        "sources": [{"conversation_id": "conv-2", "message_id": "m"}],
    }
    card = _card_from(current, episode, "topic")
    # Below the confidence floor an experience is retired without a stored flag.
    assert (card.exp_status, card.node_status, card.user_id, card.session_id) == (
        "verified",
        "archived",
        "bob",
        "conv-2",
    )


def test_experience_history_keeps_the_documented_version_fields():
    from memos.project_memory.add_entry_fields import experience_version

    stored = {
        "version": 1,
        "memory": "legacy text",
        "update_type": "duplicate",
        "archived_memory_id": "snap",
        "created_at": "2026-11-19T00:00:00Z",
        "replaced_by": "x",
        "card": {"apply_steps": "old"},
    }
    assert experience_version(stored) == {
        "version": 1,
        "card": {"apply_steps": "old"},
        "time": "2026-11-19T00:00:00Z",
    }


@pytest.mark.parametrize(("witnessed", "status"), [(True, "verified"), (False, "candidate")])
def test_witnessed_validation_lets_an_experience_be_verified(witnessed, status):
    card = {
        "task": "调整池",
        "apply_steps": "池大小设为 16",
        "validation": "12 passed",
        "signal": "test",
        "status": "verified",
        "validation_witnessed": witnessed,
    }
    draft = {"kind": "experience", "content": "池大小设为 16", "card": card}
    change = plan_new_entries(plan_for(draft))
    (experience,) = change["topics"][0]["topic"]["experiences"]
    assert experience["exp_status"] == status
    assert "validation_witnessed" not in experience["card"]


def _foreign_topic(decisions=None):
    return {
        "id": "other",
        "space_id": "space",
        "domain_id": "domain",
        "version": 3,
        "topic_name": "数据库连接",
        "topic_summary": "",
        "topic_description": "",
        "decisions": decisions or [],
        "experiences": [],
        "timeline": [],
        "sources": [],
        "anchors": [],
        "anchor_keys": [],
    }


def _recalled_rule():
    return {
        "id": "pool-rule",
        "content": "池大小设为 8",
        "time": "2026-11-19T01:00:00Z",
        "user_ids": ["user"],
        "sources": [],
        "history": [],
        "conflicts": [],
        "topic_ids": ["other"],
    }


def _recalled_card():
    return {
        "id": "lesson",
        "card": {"task": "导出超时", "apply_steps": "先查连接池"},
        "topic_ids": ["other"],
        "sources": [],
        "history": [],
    }


def test_a_decision_draft_does_not_read_a_recalled_experience_card():
    plan = plan_for({"kind": "decision", "content": "池大小设为 16"})
    other = _foreign_topic()
    other["experiences"] = [_recalled_card()]
    plan["recall_topics"] = {"other": other}
    plan["assignments"][0]["recall"] = {"draft": ["lesson"]}

    change = plan_new_entries(plan)

    assert change["recalled_topic_ids"] == []
    (decision,) = change["decision_batch"]["rows"].values()
    assert decision["content"] == "池大小设为 16"
    assert not other["experiences"] or other["experiences"][0]["id"] == "lesson"


def test_an_experience_draft_does_not_read_a_recalled_decision():
    draft = {
        "kind": "experience",
        "content": "先查连接池上限",
        "quote": "先查连接池上限",
        "card": {"task": "导出超时", "apply_steps": "先查连接池上限"},
    }
    plan = plan_for(draft)
    plan["recall_topics"] = {"other": _foreign_topic([_recalled_rule()])}
    plan["assignments"][0]["recall"] = {"draft": ["pool-rule"]}

    change = plan_new_entries(plan)

    assert change["recalled_topic_ids"] == []
    (experience,) = change["topics"][0]["topic"]["experiences"]
    assert experience["card"]["apply_steps"] == "先查连接池上限"


def test_a_staged_episode_writes_its_drafts_without_a_topic():
    plan = plan_for({"kind": "decision", "content": "池大小设为 16"})
    episode = plan["assignments"][0]["episodes"][0]
    plan["assignments"] = []
    plan["staging"] = {"episode_id": "episode", "reason": "NO_CONFIRMED_TOPIC"}
    plan["staging_episode"] = episode

    change = plan_new_entries(plan)

    # The Episode is not filed under a Topic and no Topic is created for its entries.
    assert "default_topic_id" not in change
    assert change["linked_topic_ids"] == []
    assert change["created_topic_ids"] == []
    (edit,) = change["topics"]
    assert edit["topic"]["id"] == unfiled_topic_id("space")
    assert edit["topicless"] is True
    (decision,) = change["decision_batch"]["rows"].values()
    assert decision["topic_ids"] == []
    assert decision["content"] == "池大小设为 16"
    assert "draft" in change["draft_entries"]


def test_the_plan_records_which_draft_wrote_which_entry():
    plan = plan_for({"kind": "decision", "content": "Export daily."})

    change = plan_new_entries(plan)

    (decision,) = change["decision_batch"]["rows"].values()
    written = change["draft_entries"]["draft"]
    assert written["kind"] == "decision"
    assert written["entries"] == [decision["id"]]


def test_a_committed_draft_is_not_merged_again():
    plan = plan_for({"kind": "decision", "content": "Export daily."})
    plan["assignments"][0]["episodes"][0]["drafts"][0]["committed"] = True

    change = plan_new_entries(plan)

    assert change["topics"][0]["topic"]["decisions"] == []
    assert change["draft_entries"] == {}


def _card_row(cid, intent, apply_steps):
    return {
        "id": cid,
        "card": {"task": intent, "apply_steps": apply_steps},
        "exp_status": "candidate",
        "signal": "none",
        "confidence": 0.5,
        "version": 1,
        "time": "2026-11-19T01:00:00Z",
        "user_ids": ["user"],
        "sources": [],
        "history": [],
    }


def _experience_plan(apply_steps="先查连接池上限"):
    draft = {
        "kind": "experience",
        "content": apply_steps,
        "quote": apply_steps,
        "card": {"task": "导出超时", "apply_steps": apply_steps},
    }
    data = plan_for(draft)
    data["assignments"][0]["topic"]["experiences"] = [_card_row("card", "缓存预热", "预热后再发布")]
    return data


def test_experience_relevance_and_gate_helpers():
    from types import SimpleNamespace

    from memos.project_memory.merge_experience import _merge_gate, _relevant_cards
    from memos.project_memory.types import ExperienceCard

    new = ExperienceCard(id="new", task="导出超时", apply_steps="先查连接池上限")
    related = ExperienceCard(id="related", task="导出超时", apply_steps="先查连接池上限")
    other = ExperienceCard(id="other", task="缓存预热", apply_steps="预热后再发布")
    hub = SimpleNamespace(
        judge=lambda scope, state, questions: {
            key: SimpleNamespace(value="no" if key == "same:other" else "yes") for key in questions
        }
    )

    assert _relevant_cards(hub, new, [related, other]) == [related]

    hub = SimpleNamespace(
        judge=lambda scope, state, questions: {
            key: SimpleNamespace(value="no" if scope == "exp.gate" else "yes") for key in questions
        }
    )
    proposal = {"apply_steps": "先预热再发布，预热失败改查连接池"}
    assert _merge_gate(hub, new, related, proposal) is False


def test_without_a_relevant_card_the_merge_call_is_skipped():
    data = _experience_plan()
    writer = Writer()
    writer.judge = lambda scope, state, questions: {
        key: SimpleNamespace(value="no") for key in questions
    }

    change = prepare_merge(writer, data)

    assert "exp.merge" not in writer.calls
    assert len(change["topics"][0]["topic"]["experiences"]) == 2


def test_an_experience_gate_no_adds_the_card_instead():
    data = _experience_plan()
    writer = Writer(
        {
            "exp.merge": [
                {
                    "action": "update",
                    "target_id": "card",
                    "card": {
                        "apply_steps": "先预热再发布，预热失败改查连接池",
                        "task": "导出超时",
                        "problem": "超时",
                        "apply_conditions": None,
                        "failed_attempt": None,
                        "validation": None,
                        "why": None,
                    },
                    "reason": "补充证据",
                }
            ]
        }
    )
    writer.judge = lambda scope, state, questions: {
        key: SimpleNamespace(value="no" if scope == "exp.gate" else "yes") for key in questions
    }

    change = prepare_merge(writer, data)

    assert "exp.merge" in writer.calls
    experiences = change["topics"][0]["topic"]["experiences"]
    assert [row["card"]["apply_steps"] for row in experiences] == [
        "预热后再发布",
        "先查连接池上限",
    ]
    assert any(warning.startswith("GATE_REJECTED:") for warning in change["warnings"])


def test_valid_experience_update_passes_the_merge_gate():
    data = _experience_plan()
    writer = Writer(
        {
            "exp.merge": [
                {
                    "action": "update",
                    "target_id": "card",
                    "card": {
                        "apply_steps": "先预热再发布，预热失败改查连接池",
                        "task": "导出超时",
                        "problem": "超时",
                        "apply_conditions": None,
                        "failed_attempt": None,
                        "validation": None,
                        "why": None,
                    },
                    "reason": "补充证据",
                }
            ]
        }
    )

    def judge(scope, state, questions):
        writer.calls.append(scope)
        return {key: SimpleNamespace(value="yes") for key in questions}

    writer.judge = judge
    change = prepare_merge(writer, data)
    assert writer.calls == ["exp.relevant", "exp.merge", "exp.gate"]
    (updated,) = change["topics"][0]["topic"]["experiences"]
    assert updated["card"]["apply_steps"] == "先预热再发布，预热失败改查连接池"


class TwoCardWriter(Writer):
    """Confirms every matching card in a single batch."""

    def judge(self, scope, state, questions):
        return {key: SimpleNamespace(value="yes") for key in questions}

    def write(self, scope, *args):
        self.calls.append(scope)
        if scope != "exp.merge":
            return {}
        candidates = json.loads(args[2]["{{candidates}}"])
        ids = [candidate["id"] for candidate in candidates]
        return [
            {"action": "confirm", "target_id": target, "card": None, "reason": "补充证据"}
            for target in ids
        ]


def test_one_lesson_confirms_every_card_it_supports():
    data = _experience_plan()
    data["assignments"][0]["topic"]["experiences"] = [
        _card_row("card-a", "导出超时", "先查连接池上限"),
        _card_row("card-b", "导出超时", "先看失败重试"),
    ]
    writer = TwoCardWriter()

    change = prepare_merge(writer, data)

    cards = {row["id"]: row for row in change["topics"][0]["topic"]["experiences"]}
    assert set(cards) == {"card-a", "card-b"}
    # Confirming without a verified signal appends the evidence but does not raise confidence.
    assert all(card["sources"] for card in cards.values())
    assert writer.calls.count("exp.merge") == 1
