import json

from copy import deepcopy
from types import SimpleNamespace

import pytest

from memos.project_memory.add_merge import (
    VersionConflictError,
    prepare_merge,
    rebase_append_only,
    unfiled_topic_id,
)
from memos.project_memory.judge import ModelError
from tests.project_memory import test_add_store
from tests.project_memory.helpers import model_hub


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


@pytest.mark.parametrize("reason", [None, "新版接口使用独立连接池"])
def test_existing_decision_rewrite_retains_history_and_does_not_mutate_snapshot(reason):
    initial = {
        "id": "same-decision",
        "content": "池大小设为 8",
        "time": "2026-11-19T01:00:00Z",
        "user_ids": ["user"],
        "sources": [],
        "reason": "旧服务共用连接池",
        "history": [
            {
                "content": "池大小设为 4",
                "time": "2026-11-19T00:00:00Z",
                "user_ids": ["user"],
                "sources": [],
                "reason": "已有变更依据",
            }
        ],
        "conflicts": [],
    }
    data = plan_for({"kind": "decision", "content": "池大小设为 16", "reason_quote": reason})
    data["assignments"][0]["topic"]["decisions"] = [initial]
    frozen = deepcopy(data)
    writer = JudgingWriter(
        {"dec.update": {"results": [{"n": 1, "decision_id": "same-decision", "same_as": None}]}}
    )
    change = prepare_merge(writer, data)
    proposed = change["topics"][0]["topic"]
    assert proposed["decisions"][0]["content"] == "池大小设为 16"
    assert proposed["decisions"][0]["history"][0]["reason"] == "已有变更依据"
    assert proposed["decisions"][0]["history"][1]["content"] == "池大小设为 8"
    assert proposed["decisions"][0]["history"][1]["reason"] == (reason or "")
    assert proposed["decisions"][0]["reason"] == (reason or "")
    assert proposed["decisions"][0]["sources"][0]["message_id"] == "message"
    assert change["kind"] == "modify"
    assert data == frozen
    assert writer.calls == [
        "dec.relevant",
        "dec.update",
        "dec.explicit_change",
        "dec.same_object",
        "dec.gate",
    ]
    # The change is also kept as progress on the Topic.
    (record,) = [row for row in proposed["timeline"] if "池大小设为 16" in row["content"]]
    assert "池大小设为 8" in record["content"]
    assert record["source_refs"][0]["message_id"] == "message"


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
    with pytest.raises(VersionConflictError, match="overview"):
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


def plan_with_disagreement(draft):
    plan = plan_for(draft)
    plan["assignments"][0]["topic"]["decisions"] = [
        {
            "id": "export-cadence",
            "content": "Export daily.",
            "time": "2026-11-19T01:00:00Z",
            "user_ids": ["owner"],
            "sources": [],
            "history": [],
            "conflicts": [
                {
                    "seq": 1,
                    "content": "Export hourly.",
                    "time": "2026-11-19T04:00:00Z",
                    "user_ids": ["dissenter"],
                    "sources": [],
                }
            ],
        }
    ]
    return plan


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"n": 1, "decision_id": "outside-snapshot"}],
        [{"n": 1, "decision_id": None, "same_as": "current"}],
        [{"n": 1, "decision_id": "export-cadence", "same_as": "c9"}],
        [{"n": 1, "decision_id": None}] * 2,
        [{"n": 2, "decision_id": None}],
    ],
)
def test_invalid_decision_update_raises(rows):
    plan = plan_with_disagreement({"kind": "decision", "content": "Export weekly."})
    writer = Writer({"dec.update": {"results": rows}})

    with pytest.raises(ModelError, match="Decision update"):
        prepare_merge(writer, plan)


def test_empty_topic_adds_decision_without_calling_matcher():
    plan = plan_for({"kind": "decision", "content": "Export CSV."})
    writer = Writer()

    change = prepare_merge(writer, plan)

    assert [d["content"] for d in change["topics"][0]["topic"]["decisions"]] == ["Export CSV."]
    assert writer.calls == []


def test_a_new_decision_records_its_progress_in_the_timeline():
    plan = plan_for({"kind": "decision", "content": "Export CSV."})

    change = prepare_merge(Writer(), plan)

    topic = change["topics"][0]["topic"]
    (record,) = topic["timeline"]
    assert record["content"] == "User 新增结论「Export CSV.」"
    assert record["derived_from"] == topic["decisions"][0]["id"]
    assert record["derived_content"] == "Export CSV."
    assert record["source_refs"][0]["message_id"] == "message"


def test_a_new_decision_without_timeline_writes_no_progress():
    plan = plan_for({"kind": "decision", "content": "Export CSV."})

    change = prepare_merge(Writer(), plan, entry_types={"decision"})

    assert change["topics"][0]["topic"]["timeline"] == []


def test_an_agent_report_of_the_new_decision_is_not_recorded_twice():
    """The rule and the Agent's report of it are one event: the synthesized record wins."""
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

    change = prepare_merge(Writer(), plan)

    topic = change["topics"][0]["topic"]
    (record,) = topic["timeline"]
    assert record["derived_from"] == topic["decisions"][0]["id"]
    assert change["draft_entries"]["report"]["entries"] == []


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

    change = prepare_merge(Writer(), plan)

    contents = [row["content"] for row in change["topics"][0]["topic"]["timeline"]]
    assert contents == ["User 新增结论「Export CSV.」", "README 已更新"]


def test_an_agent_restatement_before_the_member_statement_records_one_progress_entry():
    """An Agent proposal quoted before the member adopts it: the report is the record."""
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

    change = prepare_merge(Writer(), plan)

    (record,) = change["topics"][0]["topic"]["timeline"]
    assert record["content"] == "Export CSV."


def test_matcher_sees_all_current_decisions_including_earlier_drafts():
    plan = plan_with_disagreement({"kind": "decision", "content": "Export CSV."})
    row = plan["assignments"][0]
    source = row["topic"]["decisions"][0]
    row["topic"]["decisions"].append({**deepcopy(source), "id": "another"})
    drafts = row["episodes"][0]["drafts"]
    drafts.append({**drafts[0], "draft_id": "next", "content": "Export gzip."})
    hub = model_hub()
    hub.write.return_value = {
        "results": [{"n": 1, "action": "add", "decision_id": None, "same_as": None}]
    }

    changes = prepare_merge(hub, plan)

    before, after = [
        [d["id"] for d in call.args[2]["decisions"]] for call in hub.write.call_args_list
    ]
    assert before == ["export-cadence", "another"]
    created = changes["topics"][0]["topic"]["decisions"][2]
    assert after == [*before, created["id"]]


def test_explicit_new_decision_is_allowed_when_existing_decisions_are_unrelated():
    plan = plan_with_disagreement({"kind": "decision", "content": "Export CSV."})
    writer = Writer(
        {
            "dec.update": {
                "results": [{"n": 1, "action": "add", "decision_id": None, "same_as": None}]
            }
        }
    )

    change = prepare_merge(writer, plan)

    assert [entry["content"] for entry in change["topics"][0]["topic"]["decisions"]] == [
        "Export daily.",
        "Export CSV.",
    ]


def statement(topic, content, hour, action, author="alice", same_as=None):
    """One user statement merged into `topic` (None: a new Topic).

    `action` picks the model row and the judge's answer: add / reaffirm / join / revise
    (explicit change) / conflict (different view) / resolve (adopt a conflicting item)."""
    draft = {
        "kind": "decision",
        "draft_id": f"{author}-{hour}",
        "content": content,
        "quote": content,
        "authors": [author],
        "author_name": author.title(),
        "chat_time": f"2026-11-19T{hour:02}:00:00Z",
        # Each statement is its own message; one message's clauses are sibling rules instead.
        "source_refs": [
            {"message_id": f"{author}-{hour}", "source_path": "/content", "start": 0, "end": 1}
        ],
    }
    if topic is None:
        writer = Writer()
    else:
        (existing,) = topic["decisions"]
        row = {"n": 1, "decision_id": existing["id"]}
        if same_as is not None:
            row["same_as"] = same_as
        if action == "resolve":
            # The statement takes a conflicting conclusion as the conclusion to follow.
            item = next(i for i, c in enumerate(existing["conflicts"], 1))
            row["same_as"] = f"c{item}"
            writer = JudgingWriter({"dec.update": {"results": [row]}})
        else:
            writer = JudgingWriter(
                {"dec.update": {"results": [row]}},
                change="yes" if action == "revise" else "no",
            )
    change = prepare_merge(writer, plan_for(draft, topic))
    return change["topics"][0]["topic"]


def test_reaffirming_updates_the_time_and_appends_the_source():
    topic = statement(None, "Export daily.", 1, "add")
    (before,) = topic["decisions"]
    topic = statement(topic, "Export daily.", 5, "reaffirm")
    (after,) = topic["decisions"]
    assert (after["id"], after["content"], after["history"]) == (before["id"], "Export daily.", [])
    assert after["time"] == "2026-11-19T05:00:00+00:00"
    assert [s["message_id"] for s in after["sources"]] == ["alice-1", "alice-5"]
    assert after["conflicts"] == [] and [r["content"] for r in topic["timeline"]] == [
        "Alice 新增结论「Export daily.」"
    ]
    # The same statement merged again adds no second source.
    again = statement(topic, "Export daily.", 5, "reaffirm")
    assert [s["message_id"] for s in again["decisions"][0]["sources"]] == ["alice-1", "alice-5"]


def test_revising_moves_the_old_conclusion_and_its_sources_to_history():
    topic = statement(None, "Export daily.", 1, "add")
    topic = statement(topic, "Export daily.", 2, "reaffirm")
    topic = statement(topic, "Export weekly.", 6, "revise")
    (decision,) = topic["decisions"]
    assert (decision["content"], decision["time"]) == (
        "Export weekly.",
        "2026-11-19T06:00:00+00:00",
    )
    assert [s["message_id"] for s in decision["sources"]] == ["alice-6"]
    (old,) = decision["history"]
    assert (old["content"], old["sources"][0]["message_id"]) == ("Export daily.", "alice-1")
    assert old["change_sources"][0]["message_id"] == "alice-6"
    assert decision["conflicts"] == []
    record = next(row for row in topic["timeline"] if "Export weekly." in row["content"])
    assert record["content"] == "Alice 将结论从「Export daily.」改为「Export weekly.」"


def test_a_late_older_statement_keeps_the_newer_conclusion_and_goes_to_history():
    topic = statement(None, "Export daily.", 4, "add")
    late = statement(topic, "Export hourly.", 2, "revise")
    (decision,) = late["decisions"]
    assert decision["content"] == "Export daily." and decision["user_ids"] == ["alice"]
    assert [h["content"] for h in decision["history"]] == ["Export hourly."]
    assert late["timeline"] == topic["timeline"]


def test_a_revision_without_timeline_records_no_progress():
    topic = statement(None, "Export daily.", 1, "add")
    writer = JudgingWriter({"dec.update": {"results": [
        {"n": 1, "decision_id": topic["decisions"][0]["id"]}]}})  # fmt: skip
    draft = {"kind": "decision", "draft_id": "d", "content": "Export weekly.",
             "quote": "Export weekly.", "authors": ["alice"], "chat_time": "2026-11-19T06:00:00Z",
             "source_refs": [{"message_id": "m6", "source_path": "/content", "start": 0,
                              "end": 1}]}  # fmt: skip
    change = prepare_merge(writer, plan_for(draft, topic), entry_types={"decision"})
    proposed = change["topics"][0]["topic"]
    assert proposed["decisions"][0]["content"] == "Export weekly."
    assert proposed["timeline"] == topic["timeline"]


def test_decision_update_shows_the_original_quotes():
    from memos.project_memory.decision import update_inputs
    from memos.project_memory.prompts import DECISION_UPDATE
    from memos.project_memory.types import Decision, DecisionDraft, Source

    draft = DecisionDraft(
        message_id="m2", quote="Default to `false` in CI.", content="CI 默认 false", user_id="bob"
    )
    decision = Decision(
        content="默认 true",
        user_ids=["alice"],
        sources=[Source("conv", "m1", "Default to `true` everywhere.")],
    )
    inputs = update_inputs([draft], [decision], "bail")
    assert inputs["new"][0]["quote"] == "Default to `false` in CI."
    (row,) = inputs["decisions"]
    (item,) = row["items"]
    assert (item["item"], item["text"], item["quote"]) == (
        "current",
        "默认 true",
        "Default to `true` everywhere.",
    )
    assert item["members"] == ["alice"]
    assert "content" not in row
    assert "以 quote 原话为准" in DECISION_UPDATE


def test_decision_update_keeps_parallel_variants_and_name_differences_apart():
    from memos.project_memory.prompts import DECISION_UPDATE

    assert "再加一个并列的变体" in DECISION_UPDATE
    assert "接口名或参数名有一处不同就算不同" in DECISION_UPDATE


def test_decision_update_shows_recent_history_only_for_matching():
    from memos.project_memory.decision import update_inputs
    from memos.project_memory.prompts import DECISION_UPDATE
    from memos.project_memory.types import Decision, DecisionDraft, HistoryItem, Source

    draft = DecisionDraft("m9", "q", "金额放 meta", user_id="bob")
    decision = Decision(
        content="金额放 meta 字段",
        user_ids=["alice"],
        sources=[Source("conv", "m3", "Put amounts in meta.")],
        user_labels={"alice": "林工", "bob": "周工"},
    )
    decision.history = [
        HistoryItem(i, f"旧结论 {i}", "t", ["bob"], [Source("conv", f"m{i}", f"old {i}")])
        for i in (1, 2, 3)
    ]
    (row,) = update_inputs([draft], [decision], "journal")["decisions"]
    assert row["history"] == [
        {"text": "旧结论 2", "members": ["周工"], "quote": "old 2"},
        {"text": "旧结论 3", "members": ["周工"], "quote": "old 3"},
    ]
    assert "history 只用来帮你判断新决策和这条决策是不是同一件事" in DECISION_UPDATE
    assert "不能作为其它字段的取值来源" in DECISION_UPDATE


def test_decision_update_says_restating_a_conclusion_is_not_changing_it():
    from memos.project_memory.prompts import DECISION_UPDATE

    assert "只是在文档、README、注释或说明里写明、引用或复述一条已有结论" in DECISION_UPDATE
    assert "不算把它改了，填 null，按新的事处理" in DECISION_UPDATE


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
    change = prepare_merge(Writer(), plan_for(draft))
    (experience,) = change["topics"][0]["topic"]["experiences"]
    assert experience["exp_status"] == status
    assert "validation_witnessed" not in experience["card"]


class JudgingWriter(Writer):
    """Writes dec.update; the judge answers the code's questions (yes by default)."""

    def __init__(self, output=None, *, same="yes", change="yes"):
        super().__init__(output)
        self.same = same
        self.change = change
        self.questions = []

    def judge(self, scope, state, questions):
        self.calls.append(scope)
        self.questions.append((state, questions))
        value = {"dec.same_object": self.same, "dec.explicit_change": self.change}.get(scope, "yes")
        if isinstance(value, Exception):
            raise value
        return {key: SimpleNamespace(value=value) for key in questions}


def _shift_conflict(same):
    """v3 fleet: 赵工's morning-shift rule exists; 孙工 states the night-shift departure time."""
    stored = {
        "id": "morning",
        "content": "早班 6 点发车，晚到 10 分钟这班就取消。",
        "time": "2026-10-22T01:00:00Z",
        "user_ids": ["zhao"],
        "sources": [{"quote": "早班 6 点发车，晚到 10 分钟这班就取消。"}],
        "history": [],
        "conflicts": [],
    }
    data = plan_for(
        {
            "kind": "decision",
            "content": "夜班 22 点发车。",
            "quote": "夜班 22 点发车。",
            "authors": ["sun"],
            "author_name": "孙工",
        }
    )
    data["assignments"][0]["topic"]["decisions"] = [stored]
    writer = JudgingWriter(
        {"dec.update": {"results": [{"n": 1, "decision_id": "morning"}]}},
        same=same,
        change="yes",
    )
    return writer, prepare_merge(writer, data)["topics"][0]["topic"]["decisions"]


def test_a_rule_on_another_object_is_a_new_decision_not_a_revision():
    writer, decisions = _shift_conflict("no")
    assert writer.calls == ["dec.relevant", "dec.update", "dec.explicit_change", "dec.same_object"]
    assert [d["content"] for d in decisions] == [
        "早班 6 点发车，晚到 10 分钟这班就取消。",
        "夜班 22 点发车。",
    ]
    assert all(not d["conflicts"] for d in decisions)
    state, questions = next(q for q in writer.questions if "same" in q[1])
    assert state["new"]["content"] == "夜班 22 点发车。"
    assert state["existing"]["content"].startswith("早班 6 点发车")
    assert "早班和夜班" in questions["same"]["instructions"]


def test_a_later_statement_without_an_explicit_change_is_recorded_as_a_conflict():
    stored = [{"n": 1, "decision_id": "morning"}]
    data = plan_for({"kind": "decision", "content": "夜班 22 点发车。", "authors": ["sun"]})
    data["assignments"][0]["topic"]["decisions"] = [
        {
            "id": "morning",
            "content": "早班 6 点发车，晚到 10 分钟这班就取消。",
            "time": "2026-10-22T01:00:00Z",
            "user_ids": ["zhao"],
            "sources": [{"quote": "早班 6 点发车，晚到 10 分钟这班就取消。"}],
            "history": [],
            "conflicts": [],
        }
    ]
    writer = JudgingWriter({"dec.update": {"results": stored}}, same="unused", change="no")

    decisions = prepare_merge(writer, data)["topics"][0]["topic"]["decisions"]

    (decision,) = decisions
    assert decision["content"] == "早班 6 点发车，晚到 10 分钟这班就取消。"
    (conflict,) = decision["conflicts"]
    assert (conflict["content"], conflict["user_ids"]) == ("夜班 22 点发车。", ["sun"])
    assert decision["user_ids"] == ["zhao"] and decision["history"] == []
    assert writer.calls == ["dec.relevant", "dec.update", "dec.explicit_change"]


def test_decision_update_says_different_objects_are_different_matters():
    from memos.project_memory.prompts import DECISION_UPDATE

    assert "同一件事要求对象相同" in DECISION_UPDATE
    assert "「早班 6 点发车」和「夜班 22 点发车」" in DECISION_UPDATE


def test_a_disagreement_from_another_member_is_kept_as_a_conflict():
    topic = statement(None, "Export daily.", 1, "add")
    topic = statement(topic, "Export hourly.", 3, "conflict", author="bob")
    (decision,) = topic["decisions"]
    assert decision["content"] == "Export daily."
    assert decision["user_ids"] == ["alice"]
    (conflict,) = decision["conflicts"]
    assert (conflict["content"], conflict["user_ids"]) == ("Export hourly.", ["bob"])
    assert conflict["sources"][0]["message_id"] == "bob-3"
    assert [r["content"] for r in topic["timeline"]] == ["Alice 新增结论「Export daily.」"]


def test_joining_a_conflict_preserves_the_current_conclusions_sources():
    topic = statement(None, "Export daily.", 1, "add")
    topic = statement(topic, "Export hourly.", 3, "conflict", author="bob")
    (before,) = topic["decisions"]
    topic = statement(topic, "Export hourly.", 4, "join", author="carol", same_as="c1")
    (after,) = topic["decisions"]

    (conflict,) = after["conflicts"]
    assert conflict["user_ids"] == ["bob", "carol"]
    assert after["sources"] == before["sources"]


def test_one_member_keeps_one_conflict_item_when_they_restate_it():
    topic = statement(None, "Export daily.", 1, "add")
    topic = statement(topic, "Export hourly.", 3, "conflict", author="bob")
    topic = statement(topic, "Export every hour.", 4, "conflict", author="bob")
    (decision,) = topic["decisions"]
    (conflict,) = decision["conflicts"]
    assert (conflict["content"], conflict["time"]) == (
        "Export every hour.",
        "2026-11-19T04:00:00+00:00",
    )
    assert conflict["user_ids"] == ["bob"]


def test_adopting_a_disagreement_archives_the_old_and_adopted_rows():
    topic = statement(None, "Export daily.", 1, "add")
    topic = statement(topic, "Export hourly.", 3, "conflict", author="bob")
    topic = statement(topic, "Export every hour.", 7, "resolve", same_as="c1")
    (decision,) = topic["decisions"]
    assert decision["content"] == "Export hourly."
    assert decision["user_ids"] == ["bob", "alice"]
    assert decision["time"] == "2026-11-19T07:00:00+00:00"
    assert decision["conflicts"] == []
    # 表结构：当前行原地改写，旧的当前结论另插一行，所有冲突行（含被采纳的那一项）
    # 原地改为 history，补 reason、change_source。
    assert [h["content"] for h in decision["history"]] == ["Export daily.", "Export hourly."]
    assert decision["history"][0]["source"]["message_id"] == "alice-1"
    assert decision["history"][1]["source"]["message_id"] == "bob-3"
    assert decision["history"][1]["change_source"]["message_id"] == "alice-7"
    assert decision["history"][0]["reason"] == ""
    assert decision["history"][1]["reason"] == "Alice 以这一项为准"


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


def test_a_draft_can_revise_a_decision_recalled_from_another_topic():
    plan = plan_for({"kind": "decision", "content": "池大小设为 16"})
    plan["recall_topics"] = {"other": _foreign_topic([_recalled_rule()])}
    plan["assignments"][0]["recall"] = {"draft": ["pool-rule"]}
    writer = JudgingWriter({"dec.update": {"results": [{"n": 1, "decision_id": "pool-rule"}]}})

    change = prepare_merge(writer, plan)

    edits = {edit["topic"]["id"]: edit for edit in change["topics"]}
    assert set(edits) == {"topic", "other"}
    assert change["recalled_topic_ids"] == ["other"]
    assert change["kind"] == "modify"
    revised = edits["other"]["topic"]["decisions"][0]
    assert revised["content"] == "池大小设为 16"
    # The conclusion this Episode settled now reads under both Topics.
    assert revised["topic_ids"] == ["other", "topic"]
    assert edits["other"]["expected_version"] == 3
    assert edits["other"]["episode_ids"] == ["episode"]
    assert not edits["other"]["append"]["decisions"]  # a replaced row is not an append


def test_a_recalled_entry_the_draft_does_not_revise_adds_no_edit():
    plan = plan_for({"kind": "decision", "content": "池大小设为 16"})
    plan["recall_topics"] = {"other": _foreign_topic([_recalled_rule()])}
    plan["assignments"][0]["recall"] = {"draft": ["pool-rule"]}
    writer = Writer({"dec.update": {"results": [{"n": 1, "decision_id": None}]}})

    change = prepare_merge(writer, plan)

    assert [edit["topic"]["id"] for edit in change["topics"]] == ["topic"]
    assert change["recalled_topic_ids"] == []


def test_the_plan_is_not_mutated_by_a_recalled_revision():
    plan = plan_for({"kind": "decision", "content": "池大小设为 16"})
    plan["recall_topics"] = {"other": _foreign_topic([_recalled_rule()])}
    plan["assignments"][0]["recall"] = {"draft": ["pool-rule"]}
    writer = JudgingWriter({"dec.update": {"results": [{"n": 1, "decision_id": "pool-rule"}]}})

    prepare_merge(writer, plan)

    assert plan["recall_topics"]["other"]["decisions"][0]["content"] == "池大小设为 8"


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

    change = prepare_merge(Writer(), plan)

    assert change["recalled_topic_ids"] == []
    (decision,) = change["topics"][0]["topic"]["decisions"]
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

    change = prepare_merge(Writer(), plan)

    assert change["recalled_topic_ids"] == []
    (experience,) = change["topics"][0]["topic"]["experiences"]
    assert experience["card"]["apply_steps"] == "先查连接池上限"


def test_a_staged_episode_writes_its_drafts_without_a_topic():
    plan = plan_for({"kind": "decision", "content": "池大小设为 16"})
    episode = plan["assignments"][0]["episodes"][0]
    plan["assignments"] = []
    plan["staging"] = {"episode_id": "episode", "reason": "NO_CONFIRMED_TOPIC"}
    plan["staging_episode"] = episode

    change = prepare_merge(Writer(), plan)

    # The Episode is not filed under a Topic and no Topic is created for its entries.
    assert "default_topic_id" not in change
    assert change["linked_topic_ids"] == []
    assert change["created_topic_ids"] == []
    (edit,) = change["topics"]
    assert edit["topic"]["id"] == unfiled_topic_id("space")
    assert edit["topicless"] is True
    (decision,) = edit["topic"]["decisions"]
    assert decision["content"] == "池大小设为 16"
    assert "draft" in change["draft_entries"]


def test_the_plan_records_which_draft_wrote_which_entry():
    plan = plan_for({"kind": "decision", "content": "Export daily."})

    change = prepare_merge(Writer(), plan)

    (decision,) = change["topics"][0]["topic"]["decisions"]
    written = change["draft_entries"]["draft"]
    assert written["kind"] == "decision"
    assert decision["id"] in written["entries"]
    # The decision's progress entry is written by the same draft.
    assert len(written["entries"]) == 2
    assert any(entry.startswith("timeline_") for entry in written["entries"])


def test_a_committed_draft_is_not_merged_again():
    plan = plan_for({"kind": "decision", "content": "Export daily."})
    plan["assignments"][0]["episodes"][0]["drafts"][0]["committed"] = True

    change = prepare_merge(Writer(), plan)

    assert change["topics"][0]["topic"]["decisions"] == []
    assert change["draft_entries"] == {}


class InputWriter(Writer):
    """A Writer that also keeps what each write call was given."""

    def __init__(self, output=None):
        super().__init__(output)
        self.inputs = []

    def write(self, scope, *args):
        self.inputs.append((scope, args[-1] if args else None))
        return super().write(scope, *args)


def test_an_irrelevant_decision_is_not_compared_or_updated():
    related = {
        "id": "related",
        "content": "池大小设为 8",
        "time": "2026-11-19T01:00:00Z",
        "user_ids": ["user"],
        "sources": [],
        "history": [],
        "conflicts": [],
    }
    other = {
        "id": "other",
        "content": "缓存过期时间设为 5 分钟",
        "time": "2026-11-19T01:00:00Z",
        "user_ids": ["user"],
        "sources": [],
        "history": [],
        "conflicts": [],
    }
    data = plan_for({"kind": "decision", "content": "池大小设为 16"})
    data["assignments"][0]["topic"]["decisions"] = [related, other]
    writer = InputWriter({"dec.update": {"results": [{"n": 1, "decision_id": None}]}})
    writer.judge = lambda scope, state, questions: {
        key: SimpleNamespace(value="no" if key == "rel:other" else "yes") for key in questions
    }

    prepare_merge(writer, data)

    update = next(inputs for scope, inputs in writer.inputs if scope == "dec.update")
    assert [row["id"] for row in update["decisions"]] == ["related"]


def test_a_merge_gate_no_adds_the_statement_instead():
    initial = {
        "id": "same-decision",
        "content": "池大小设为 8",
        "time": "2026-11-19T01:00:00Z",
        "user_ids": ["user"],
        "sources": [],
        "history": [],
        "conflicts": [],
    }
    data = plan_for({"kind": "decision", "content": "池大小设为 16"})
    data["assignments"][0]["topic"]["decisions"] = [initial]
    writer = JudgingWriter(
        {"dec.update": {"results": [{"n": 1, "decision_id": "same-decision", "same_as": None}]}}
    )
    writer.judge = lambda scope, state, questions: {
        key: SimpleNamespace(value="no" if scope == "dec.gate" else "yes") for key in questions
    }

    change = prepare_merge(writer, data)

    decisions = change["topics"][0]["topic"]["decisions"]
    assert [row["content"] for row in decisions] == ["池大小设为 8", "池大小设为 16"]
    assert any(warning.startswith("GATE_REJECTED:") for warning in change["warnings"])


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
    writer = JudgingWriter()
    writer.judge = lambda scope, state, questions: {
        key: SimpleNamespace(value="no") for key in questions
    }

    change = prepare_merge(writer, data)

    assert "exp.merge" not in writer.calls
    assert len(change["topics"][0]["topic"]["experiences"]) == 2


def test_an_experience_gate_no_adds_the_card_instead():
    data = _experience_plan()
    writer = JudgingWriter(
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


def _two_rules():
    base = {
        "time": "2026-11-19T01:00:00Z",
        "user_ids": ["user"],
        "sources": [],
        "history": [],
        "conflicts": [],
        "topic_ids": ["topic"],
    }
    return [
        {**base, "id": "pool-rule", "content": "池大小设为 8"},
        {**base, "id": "timeout-rule", "content": "超时设为 30 秒"},
    ]


class TwoTargetWriter(Writer):
    """Names one rule on the whole shortlist, then the other when asked about it alone."""

    def judge(self, scope, state, questions):
        return {key: SimpleNamespace(value="yes") for key in questions}

    def write(self, scope, prompt, inputs):
        self.calls.append(scope)
        if scope != "dec.update":
            return {}
        ids = [decision["id"] for decision in inputs["decisions"]]
        if ids == ["pool-rule", "timeout-rule"]:
            return {"results": [{"n": 1, "decision_id": "pool-rule", "same_as": None}]}
        if ids == ["timeout-rule"]:
            return {"results": [{"n": 1, "decision_id": "timeout-rule", "same_as": None}]}
        return {"results": [{"n": 1, "decision_id": None, "same_as": None}]}


def test_one_draft_updates_every_rule_it_corrects():
    plan = plan_for({"kind": "decision", "content": "池大小设为 16，超时设为 60 秒"})
    plan["assignments"][0]["topic"]["decisions"] = _two_rules()
    writer = TwoTargetWriter()

    change = prepare_merge(writer, plan)

    updated = {row["id"]: row["content"] for row in change["topics"][0]["topic"]["decisions"]}
    assert updated == {
        "pool-rule": "池大小设为 16，超时设为 60 秒",
        "timeout-rule": "池大小设为 16，超时设为 60 秒",
    }
    # One call for the shortlist, one more for the rule the first call did not name.
    assert writer.calls.count("dec.update") == 2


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


def test_one_draft_rejected_by_two_merge_checks_is_added_once():
    plan = plan_for({"kind": "decision", "content": "池大小设为 16，超时设为 60 秒"})
    plan["assignments"][0]["topic"]["decisions"] = _two_rules()
    writer = TwoTargetWriter()
    writer.judge = lambda scope, state, questions: {
        key: SimpleNamespace(value="no" if scope == "dec.gate" else "yes") for key in questions
    }

    change = prepare_merge(writer, plan)
    topic = change["topics"][0]["topic"]
    assert [row["content"] for row in topic["decisions"]] == [
        "池大小设为 8",
        "超时设为 30 秒",
        "池大小设为 16，超时设为 60 秒",
    ]
    assert len(topic["timeline"]) == 1
    assert len(change["draft_entries"]["draft"]["entries"]) == 2
