from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.project_memory.add_merge import (
    prepare_merge,
    rebase_append_only,
    refresh_metadata,
)
from memos.project_memory.judge import ModelError
from tests.project_memory import test_add_store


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
        "source": {},
        "reason": "旧服务共用连接池",
        "history": [
            {
                "content": "池大小设为 4",
                "time": "2026-11-19T00:00:00Z",
                "user_ids": ["user"],
                "source": {},
                "reason": "已有变更依据",
            }
        ],
        "conflicts": [],
    }
    data = plan_for({"kind": "decision", "content": "池大小设为 16", "reason_quote": reason})
    data["assignments"][0]["topic"]["decisions"] = [initial]
    frozen = deepcopy(data)
    writer = Writer(
        {
            "dec.update": {
                "results": [
                    {"n": 1, "decision_id": "same-decision", "same_as": None, "action": "rewrite"}
                ]
            }
        }
    )
    change = prepare_merge(writer, data)
    proposed = change["topics"][0]["topic"]
    assert proposed["decisions"][0]["content"] == "池大小设为 16"
    assert proposed["decisions"][0]["history"][0]["reason"] == "已有变更依据"
    assert proposed["decisions"][0]["history"][1]["content"] == "池大小设为 8"
    assert proposed["decisions"][0]["history"][1]["reason"] == (reason or "")
    assert proposed["decisions"][0]["reason"] == (reason or "")
    assert proposed["decisions"][0]["source"]["message_id"] == "message"
    assert change["kind"] == "modify"
    assert data == frozen
    assert writer.calls == ["dec.update"]
    # The owner's own change is also kept as progress on the Topic.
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
    row["metadata"] = {"topic_summary": "Stale metadata from a previous attempt"}

    change = prepare_merge(Writer(), plan)

    assert change["attachment"] == marker
    assert change["created_topic_ids"] == ["topic"]
    assert change["topics"][0]["topic"]["topic_summary"] == "Already published"
    assert change["topics"][0]["expected_version"] == 1


def test_append_rebase_keeps_concurrent_entries_and_rewrites_metadata():
    plan = plan_for({"kind": "timeline", "content": "池大小设为 16"})
    change = prepare_merge(Writer(), plan)
    assert change["kind"] == "append"
    base = change["topics"][0]["topic"]
    concurrent = {
        **base,
        "version": 2,
        "timeline": [{"id": "another", "content": "Ready for release"}],
    }
    rebased = rebase_append_only(change, [concurrent])
    assert rebased["topics"][0]["expected_version"] == 2
    items = rebased["topics"][0]["topic"]["timeline"]
    assert len(items) == 2 and items[0]["id"] == "another"
    writer = Writer(
        {"episode.metadata": {"summary": "已发布 99 台机器", "description": "后续扩大部署"}}
    )
    ready = refresh_metadata(writer, rebased, plan, [base | {"version": 2}])
    assert writer.calls == ["episode.metadata", "episode.metadata"]
    proposed = ready["topics"][0]["topic"]
    assert "99" not in proposed["topic_summary"]
    assert "后续" not in proposed["topic_description"]


def test_m05_adds_experience_from_draft_with_evidence():
    draft = {
        "kind": "experience",
        "content": "池大小设为 16",
        "card": {"task_intent": "调整池", "principle": "池大小设为 16"},
    }
    writer = Writer()
    change = prepare_merge(writer, plan_for(draft))
    (experience,) = change["topics"][0]["topic"]["experiences"]
    assert experience["card"]["principle"] == "池大小设为 16"
    assert experience["sources"][0]["message_id"] == "message"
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
    topic["sources"] = [{"conversation_id": "session", "user_id": "earlier", "agent_id": "cli"}]
    change = prepare_merge(Writer(), data)
    assert change["kind"] == "append"
    (source,) = change["topics"][0]["topic"]["sources"]
    assert source["user_id"] == ["earlier", "user"]
    concurrent = {
        **topic,
        "version": 2,
        "sources": [{"conversation_id": "session", "user_id": "concurrent"}],
    }
    rebased = rebase_append_only(change, [concurrent])
    (source,) = rebased["topics"][0]["topic"]["sources"]
    assert source["user_id"] == ["concurrent", "earlier", "user"]


def test_experience_update_preserves_migrated_topic_links():
    data = plan_for({"kind": "experience", "content": "池大小设为 16"})
    data["assignments"][0]["topic"]["experiences"] = [
        {"id": "old", "card": {"principle": "池大小设为 16"}, "legacy_topic_ids": ["secondary"]},
    ]
    writer = Writer({"exp.merge": {"action": "confirm", "target_id": "old"}})
    change = prepare_merge(writer, data)
    (row,) = change["topics"][0]["topic"]["experiences"]
    assert row["id"] == "old"
    assert row["legacy_topic_ids"] == ["secondary"]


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
    first = ExperienceCard(principle="1. 串行执行", signal="test")
    experience.apply(
        store, episode("e1", "user_b", "2026-11-01T10:00:00+08:00"), first, "add", None, None, ""
    )
    assert first.confidence == pytest.approx(0.5)

    again = ExperienceCard(principle="1. 串行执行", signal="test")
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

    better = ExperienceCard(principle="1. 读之前入队", exp_status=EXP_VERIFIED, signal="test")
    experience.apply(
        store,
        episode("e3", "user_e", "2026-11-03T10:00:00+08:00"),
        better,
        "update",
        first,
        {"principle": "1. 读之前入队"},
        "",
    )
    assert first.confidence == pytest.approx(0.65)
    assert first.version == 2 and first.principle == "1. 读之前入队"
    assert set(first.author_ids) == {"user_b", "user_d", "user_e"}
    assert first.time == "2026-11-03T10:00:00+08:00"
    assert len(first.sources) == 3 and len(first.history) == 1
    (archived,) = [c for c in store.cards.values() if c.node_status == "archived"]
    assert archived.merged_into == first.id and archived.principle == "1. 串行执行"
    assert first.history[0]["archived_memory_id"] == archived.id


def plan_with_disagreement(draft):
    plan = plan_for(draft)
    plan["assignments"][0]["topic"]["decisions"] = [
        {
            "id": "export-cadence",
            "content": "Export daily.",
            "time": "2026-11-19T01:00:00Z",
            "user_ids": ["owner"],
            "source": {},
            "history": [],
            "conflicts": [
                {
                    "seq": 1,
                    "content": "Export hourly.",
                    "time": "2026-11-19T04:00:00Z",
                    "user_ids": ["dissenter"],
                    "source": {},
                }
            ],
        }
    ]
    return plan


@pytest.mark.parametrize("same_as", [None, "current"])
@pytest.mark.parametrize("draft_time", ["2026-11-19T03:00:00Z", "2026-11-19T05:00:00Z"])
def test_disagreement_changes_respect_the_members_existing_item_time(same_as, draft_time):
    content = "Export daily." if same_as else "Export weekly."
    plan = plan_with_disagreement(
        {
            "kind": "decision",
            "content": content,
            "quote": content,
            "authors": ["dissenter"],
            "chat_time": draft_time,
        }
    )
    writer = Writer(
        {"dec.update": {"results": [{"n": 1, "decision_id": "export-cadence", "same_as": same_as}]}}
    )

    change = prepare_merge(writer, plan)
    (result,) = change["topics"][0]["topic"]["decisions"]

    assert result["content"] == "Export daily."
    if draft_time == "2026-11-19T03:00:00Z":
        assert result["user_ids"] == ["owner"]
        assert result["conflicts"][0]["content"] == "Export hourly."
        assert result["history"] == []
    elif same_as:
        assert set(result["user_ids"]) == {"owner", "dissenter"}
        assert result["conflicts"] == []
        assert result["history"][0]["reason"] == ""
    else:
        assert result["conflicts"][0]["content"] == "Export weekly."


@pytest.mark.parametrize(
    ("draft_time", "should_resolve"),
    [
        ("2026-11-19T03:00:00Z", False),
        ("2026-11-19T05:00:00Z", True),
    ],
)
def test_resolution_does_not_archive_a_newer_choice(draft_time, should_resolve):
    plan = plan_with_disagreement(
        {
            "kind": "decision",
            "content": "Export daily.",
            "authors": ["facilitator"],
            "chat_time": draft_time,
            "final": True,
            "listed": ["Export daily.", "Export hourly."],
        }
    )
    writer = Writer(
        {
            "dec.update": {
                "results": [
                    {
                        "n": 1,
                        "decision_id": "export-cadence",
                        "same_as": "current",
                        "action": "resolve",
                        "informed": {"current": "Export daily.", "c1": "Export hourly."},
                    }
                ]
            }
        }
    )

    change = prepare_merge(writer, plan)
    (result,) = change["topics"][0]["topic"]["decisions"]

    assert result["content"] == "Export daily."
    if should_resolve:
        assert result["conflicts"] == []
        assert result["history"][0]["reason"] == ""
    else:
        assert result["conflicts"][0]["content"] == "Export hourly."
        assert result["history"] == []


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [{"n": 1, "action": "rewrite", "decision_id": "outside-snapshot"}],
        [{"n": 1, "action": "rewrite", "decision_id": None}],
        [{"n": 1, "action": "add"}],
        [{"n": 1, "action": "add", "decision_id": None}] * 2,
        [{"n": 1, "action": "join", "decision_id": "export-cadence", "same_as": "c2"}],
    ],
)
def test_invalid_decision_update_cannot_add_a_new_current_decision(rows):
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


def test_matcher_sees_all_current_decisions_including_earlier_drafts():
    plan = plan_with_disagreement({"kind": "decision", "content": "Export CSV."})
    row = plan["assignments"][0]
    source = row["topic"]["decisions"][0]
    row["topic"]["decisions"].append({**deepcopy(source), "id": "another"})
    drafts = row["episodes"][0]["drafts"]
    drafts.append({**drafts[0], "draft_id": "next", "content": "Export gzip."})
    hub = Mock()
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


def with_stance(topic, author, content, hour, *, same_as=None, confirms=None):
    draft = {
        "kind": "decision",
        "draft_id": f"{author}-{hour}",
        "content": content,
        "quote": content,
        "authors": [author],
        "author_name": author.title(),
        "chat_time": f"2026-11-19T{hour:02}:00:00Z",
        "final": confirms is not None,
        "listed": list((confirms or {}).values()),
        # Each stance is its own message; one message's clauses are sibling rules instead.
        "source_refs": [
            {"message_id": f"{author}-{hour}", "source_path": "/content", "start": 0, "end": 1}
        ],
    }
    writer = Writer()
    if topic is not None:
        (existing,) = topic["decisions"]
        writer.output["dec.update"] = {
            "results": [
                {
                    "n": 1,
                    "decision_id": existing["id"],
                    "same_as": same_as,
                    "action": "resolve" if confirms else "join" if same_as else "conflict",
                    "informed": confirms or {},
                }
            ]
        }
    change = prepare_merge(writer, plan_for(draft, topic))
    return change["topics"][0]["topic"]


@pytest.mark.parametrize("reaffirm", [False, True], ids=["join", "reaffirm"])
def test_newer_member_stance_survives_out_of_order_rewrite(reaffirm):
    topic = with_stance(None, "alice", "Export daily.", 1)
    topic = with_stance(topic, "bob", "Export daily.", 2 if reaffirm else 5, same_as="current")
    if reaffirm:
        (before_reaffirmation,) = topic["decisions"]
        topic = with_stance(topic, "bob", "Export daily.", 5, same_as="current")
        (after_reaffirmation,) = topic["decisions"]
        assert after_reaffirmation["version"] == before_reaffirmation["version"]

    (before,) = topic["decisions"]
    assert before["user_ids"] == ["alice", "bob"]
    assert before["time"] == "2026-11-19T01:00:00+00:00"
    late = with_stance(topic, "bob", "Export weekly.", 3)
    assert late["decisions"] == [before]

    fresh = with_stance(topic, "bob", "Export weekly.", 6)
    (rewritten,) = fresh["decisions"]
    assert rewritten["content"] == "Export weekly."
    assert rewritten["history"][0]["user_ids"] == ["alice", "bob"]


def test_late_move_cannot_withdraw_a_newer_stance_on_an_alternative():
    topic = with_stance(None, "alice", "Export daily.", 1)
    topic = with_stance(topic, "bob", "Export hourly.", 2)
    topic = with_stance(topic, "carol", "Export hourly.", 5, same_as="c1")

    late = with_stance(topic, "carol", "Export daily.", 3, same_as="current")
    assert late["decisions"] == topic["decisions"]


def test_resolution_respects_newer_member_support_on_an_active_alternative():
    topic = with_stance(None, "alice", "Export daily.", 1)
    topic = with_stance(topic, "bob", "Export hourly.", 2)
    topic = with_stance(topic, "bob", "Export hourly.", 5, same_as="c1")
    (before,) = topic["decisions"]
    assert before["conflicts"][0]["time"] == "2026-11-19T02:00:00+00:00"

    disclosed = {"current": "Export daily.", "c1": "Export hourly."}
    late = with_stance(topic, "carol", "Export daily.", 3, same_as="current", confirms=disclosed)
    assert late["decisions"] == [before]

    fresh = with_stance(topic, "carol", "Export daily.", 6, same_as="current", confirms=disclosed)
    (resolved,) = fresh["decisions"]
    assert resolved["conflicts"] == []
    assert resolved["history"][0]["content"] == "Export hourly."


def resolved_export_cadence():
    topic = with_stance(None, "alice", "Export daily.", 1)
    topic = with_stance(topic, "bob", "Export hourly.", 2)
    disclosed = {"current": "Export daily.", "c1": "Export hourly."}
    return with_stance(topic, "carol", "Export daily.", 6, same_as="current", confirms=disclosed)


@pytest.mark.parametrize(
    ("author", "content", "hour", "fresh"),
    [
        ("alice", "Export weekly.", 3, False),
        ("bob", "Export hourly.", 3, False),
        ("bob", "Export hourly.", 7, True),
    ],
    ids=["current-supporter", "archived-supporter", "new-disagreement"],
)
def test_resolution_fences_delayed_statements_from_all_affected_members(
    author, content, hour, fresh
):
    topic = resolved_export_cadence()
    (before,) = topic["decisions"]
    assert before["content"] == "Export daily."
    assert before["conflicts"] == []
    assert before["time"] == "2026-11-19T06:00:00+00:00"

    (after,) = with_stance(topic, author, content, hour)["decisions"]
    if fresh:
        (conflict,) = after["conflicts"]
        assert conflict["content"] == content
        assert conflict["user_ids"] == [author]
        assert after["time"] == before["time"]
        assert after["history"] == before["history"]
    else:
        assert after == before


def test_active_option_time_bounds_older_stored_member_watermark():
    topic = resolved_export_cadence()
    (stored,) = topic["decisions"]
    stored["_member_stance_times"]["alice"] = "2026-11-19T01:00:00+00:00"

    late = with_stance(topic, "alice", "Export weekly.", 3)
    assert late["decisions"] == [stored]


def test_rewrite_uses_replaced_current_stances_not_unrelated_alternative_stances():
    topic = with_stance(None, "alice", "Export daily.", 1)
    alternative = with_stance(topic, "carol", "Export hourly.", 5)

    allowed = with_stance(alternative, "alice", "Export weekly.", 3)
    (decision,) = allowed["decisions"]
    assert decision["content"] == "Export weekly."
    assert decision["conflicts"][0]["content"] == "Export hourly."

    supported = with_stance(alternative, "bob", "Export daily.", 5, same_as="current")
    late = with_stance(supported, "alice", "Export weekly.", 3)
    assert late["decisions"] == supported["decisions"]


def test_archived_member_stance_still_fences_an_older_statement():
    topic = with_stance(None, "alice", "Export daily.", 1)
    topic = with_stance(topic, "bob", "Export daily.", 5, same_as="current")
    topic = with_stance(topic, "alice", "Export weekly.", 6)
    (current,) = topic["decisions"]
    assert current["user_ids"] == ["alice"]

    late = with_stance(topic, "bob", "Export hourly.", 3)
    assert late["decisions"] == [current]


def test_decision_update_shows_the_original_quotes():
    from memos.project_memory.decision import update_inputs
    from memos.project_memory.prompts import DECISION_UPDATE
    from memos.project_memory.types import ConflictItem, Decision, DecisionDraft, Source

    draft = DecisionDraft(
        message_id="m2", quote="Default to `false` in CI.", content="CI 默认 false", user_id="bob"
    )
    decision = Decision(
        content="默认 true",
        user_ids=["alice"],
        source=Source("conv", "m1", "Default to `true` everywhere."),
    )
    decision.conflicts.append(
        ConflictItem(1, "默认 auto", None, ["carol"], Source("conv", "m3", "Use `auto`."))
    )
    inputs = update_inputs([draft], [decision], "bail")
    assert inputs["new"][0]["quote"] == "Default to `false` in CI."
    quotes = [item["quote"] for item in inputs["decisions"][0]["items"]]
    assert quotes == ["Default to `true` everywhere.", "Use `auto`."]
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
        source=Source("conv", "m3", "Put amounts in meta."),
        user_labels={"alice": "林工", "bob": "周工"},
    )
    decision.history = [
        HistoryItem(i, f"旧结论 {i}", "t", ["bob"], Source("conv", f"m{i}", f"old {i}"))
        for i in (1, 2, 3)
    ]
    (row,) = update_inputs([draft], [decision], "journal")["decisions"]
    assert row["history"] == [
        {"text": "旧结论 2", "members": ["周工"], "quote": "old 2"},
        {"text": "旧结论 3", "members": ["周工"], "quote": "old 3"},
    ]
    assert [item["item"] for item in row["items"]] == ["current"], "history 不是可选的项"
    assert "history 只用来帮你判断新决策和这条决策是不是同一件事" in DECISION_UPDATE
    assert "不能填进 same_as，也不能作为动作的对象" in DECISION_UPDATE


def test_decision_update_says_restating_a_conclusion_is_not_changing_it():
    from memos.project_memory.prompts import DECISION_UPDATE

    assert "只是在文档、README、注释或说明里写明、引用或复述一条已有结论" in DECISION_UPDATE
    assert "不算把它改了，填 null，按新的事处理" in DECISION_UPDATE


@pytest.mark.parametrize(
    ("author", "recorded"),
    [("other", True), ("newcomer", False)],
    ids=["own-conflict-updated", "new-conflict-appended"],
)
def test_changing_ones_own_conflicting_position_is_recorded(author, recorded):
    stored = {
        "id": "same-decision",
        "content": "池大小设为 8",
        "time": "2026-11-19T01:00:00Z",
        "user_ids": ["user"],
        "source": {},
        "history": [],
        "conflicts": [
            {
                "seq": 1,
                "content": "池大小设为 12",
                "time": "2026-11-19T02:00:00Z",
                "user_ids": ["other"],
                "source": {},
            }
        ],
    }
    data = plan_for(
        {"kind": "decision", "content": "池大小设为 16", "authors": [author], "author_name": author}
    )
    data["assignments"][0]["topic"]["decisions"] = [stored]
    writer = Writer(
        {
            "dec.update": {
                "results": [
                    {"n": 1, "decision_id": "same-decision", "same_as": None, "action": "conflict"}
                ]
            }
        }
    )
    proposed = prepare_merge(writer, data)["topics"][0]["topic"]
    changes = [row["content"] for row in proposed["timeline"]]
    if recorded:
        assert changes == [f"{author} 将结论从「池大小设为 12」改为「池大小设为 16」"]
    else:
        assert changes == []


def test_experience_rows_in_the_previous_shape_are_still_read():
    from memos.project_memory.add_merge import _card_from

    episode = {"space_id": "space"}
    legacy = {
        "id": "old",
        "card": {"principle": "p"},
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
        "card": {"principle": "p"},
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
        "card": {"principle": "old"},
    }
    assert experience_version(stored) == {
        "version": 1,
        "card": {"principle": "old"},
        "time": "2026-11-19T00:00:00Z",
    }


@pytest.mark.parametrize(("witnessed", "status"), [(True, "verified"), (False, "candidate")])
def test_witnessed_validation_lets_an_experience_be_verified(witnessed, status):
    card = {
        "task_intent": "调整池",
        "principle": "池大小设为 16",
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
    """dec.update says the new rule conflicts; the judge answers the same-object question."""

    def __init__(self, same, output):
        super().__init__(output)
        self.same = same
        self.questions = []

    def judge(self, scope, state, questions):
        self.calls.append(scope)
        self.questions.append((state, questions))
        if isinstance(self.same, Exception):
            raise self.same
        return {"same": SimpleNamespace(value=self.same)}


def _shift_conflict(same):
    """v3 fleet: 赵工's morning-shift rule exists; 孙工 states the night-shift departure time."""
    stored = {
        "id": "morning",
        "content": "早班 6 点发车，晚到 10 分钟这班就取消。",
        "time": "2026-10-22T01:00:00Z",
        "user_ids": ["zhao"],
        "source": {"quote": "早班 6 点发车，晚到 10 分钟这班就取消。"},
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
        same,
        {
            "dec.update": {
                "results": [
                    {"n": 1, "decision_id": "morning", "same_as": None, "action": "conflict"}
                ]
            }
        },
    )
    return writer, prepare_merge(writer, data)["topics"][0]["topic"]["decisions"]


def test_a_rule_on_another_object_is_a_new_decision_not_a_conflict():
    writer, decisions = _shift_conflict("no")
    assert writer.calls == ["dec.update", "dec.same_object"]
    assert [d["content"] for d in decisions] == [
        "早班 6 点发车，晚到 10 分钟这班就取消。",
        "夜班 22 点发车。",
    ]
    assert all(not d["conflicts"] for d in decisions)
    state, questions = writer.questions[0]
    assert state["new"]["content"] == "夜班 22 点发车。"
    assert state["existing"]["content"].startswith("早班 6 点发车")
    assert "早班和夜班" in questions["same"]["instructions"]


@pytest.mark.parametrize("same", ["yes", "unsure", ModelError("judge down")])
def test_same_object_or_any_doubt_keeps_the_conflict(same):
    _, decisions = _shift_conflict(same)
    (decision,) = decisions
    assert [c["content"] for c in decision["conflicts"]] == ["夜班 22 点发车。"]


def test_decision_update_says_different_objects_are_different_matters():
    from memos.project_memory.prompts import DECISION_UPDATE

    assert "同一件事要求对象相同" in DECISION_UPDATE
    assert "「早班 6 点发车」和「夜班 22 点发车」" in DECISION_UPDATE
