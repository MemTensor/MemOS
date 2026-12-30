"""Membership, evidence and revision semantics of the S4 Experience writer."""

from copy import deepcopy

import pytest

from memos.project_memory.add_merge import prepare_merge
from tests.project_memory.test_experience_batches import (
    Hub,
    action,
    assert_draft_dropped,
    assert_draft_inserted,
    plan_with,
)


def change(key="X", op="update", **fields):
    return {
        **action(key, op),
        "card": {
            "task": "导出超时",
            "problem": "连接超时",
            "apply_steps": "检查连接池",
            "why": None,
            "apply_conditions": None,
            "failed_attempt": None,
            "validation": None,
            **fields,
        },
    }


def prepared(plan, *actions):
    return prepare_merge(Hub(lambda _: list(actions)), plan)


@pytest.mark.parametrize("op", ["update", "confirm", "refute"])
def test_archive_precedes_author_time_and_evidence_changes(op):
    plan = plan_with("X")
    for assign in plan["assignments"]:
        x = assign["topic"]["experiences"][0]
        x.update(user_ids=["alice"], confidence=0.65, time="2026-01-01T00:00:00Z")
        x["card"]["problem"] = "连接超时"
        d = assign["episodes"][0]["drafts"][0]
        d["card"].update(
            validation_witnessed=True, status="verified", signal="test", validation="ok"
        )
    before = deepcopy(x)
    result = prepared(plan, action("X") if op == "confirm" else change(op=op, why="容量不足"))
    row = result["topics"][0]["topic"]["experiences"][0]
    assert row["version"] == (1 if op == "confirm" else 2)
    (revision,) = row["history"]
    assert revision["time"] == before["time"]
    assert revision["user_ids"] == ["alice"]
    assert revision["confidence"] == 0.65
    assert revision["source_count"] == 0
    assert revision["version"] == before["version"]
    assert revision["revision_id"] != row["revision_id"]
    assert row["sources"][-1]["action"] == op
    assert revision["card"]["why"] is None
    assert row["user_ids"] != revision["user_ids"]


def test_confirm_history_is_flat_and_does_not_change_content_version():
    plan = plan_with("X")
    for a in plan["assignments"]:
        ep = a["episodes"][0]
        ep["drafts"].append({**ep["drafts"][0], "draft_id": "next"})
    result = prepared(plan, action("X"))
    row = result["topics"][0]["topic"]["experiences"][0]
    assert [s["source_count"] for s in row["history"]] == [0, 1]
    assert all("history" not in s and "sources" not in s for s in row["history"])
    assert len({row["revision_id"], *(s["revision_id"] for s in row["history"])}) == 3
    assert row["version"] == 1
    assert len(row["sources"]) == 2


@pytest.mark.parametrize("checkpoint", [True, False])
def test_invalid_confirmation_drops_only_that_action_without_implicit_add(checkpoint):
    from contextlib import nullcontext

    from memos.project_memory.entry_checkpoint import checkpoints

    hub = Hub(lambda ids: [action("nonexistent"), action("Y")])
    with checkpoints({}, lambda delta: None) if checkpoint else nullcontext():
        change_set = prepare_merge(hub, plan_with("X", "Y"))
    assert hub.batches == [["X", "Y"], ["X"]]
    assert change_set["draft_entries"]["draft"]["entries"] == ["Y"]
    assert not any(e["append"]["experiences"] for e in change_set["topics"])


@pytest.mark.parametrize(("limit", "calls"), [(0, 1), (1, 2), (2, 3)])
def test_bad_modify_only_retries_its_target_and_preserves_sibling(monkeypatch, limit, calls):
    from unittest.mock import patch

    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", str(limit))
    hub = Hub(lambda ids: [action("X", "update"), *([action("Y")] if "Y" in ids else [])])
    with patch("memos.project_memory.merge_experience.logger.warning") as warning:
        result = prepare_merge(hub, plan_with("X", "Y"))
    assert warning.call_count == 1
    assert hub.batches == [["X", "Y"]] + [["X"]] * (calls - 1)
    assert result["draft_entries"]["draft"]["entries"] == ["Y"]
    x, y = result["topics"][0]["topic"]["experiences"]
    assert x == result["topics"][0]["basis"]["experiences"][0]
    assert y["version"] == 1 and len(y["sources"]) == 1
    assert not any(e["append"]["experiences"] for e in result["topics"])


def test_corrected_action_keeps_sibling_and_includes_feedback():
    import json

    class RepairHub(Hub):
        def write(self, scope, prompt, inputs, placeholders):
            if self.batches:
                assert "validation_error" in json.loads(placeholders["{{new_card}}"])
            return super().write(scope, prompt, inputs, placeholders)

    hub = RepairHub(
        lambda ids: [action("X", "update"), action("Y")] if "Y" in ids else [change("X")]
    )
    result = prepare_merge(hub, plan_with("X", "Y"))
    assert hub.batches == [["X", "Y"], ["X"]]
    assert result["draft_entries"]["draft"]["entries"] == ["X", "Y"]
    assert [len(r["sources"]) for r in result["topics"][0]["topic"]["experiences"]] == [1, 1]


@pytest.mark.parametrize("topicless", [False, True])
def test_recall_and_merge_both_see_topics_and_original_context(topicless):
    import json

    class ContextHub(Hub):
        def judge(self, scope, state, questions):
            self.judgment = state
            assert "Topic" in questions["same:X"]["question"]
            return super().judge(scope, state, questions)

        def write(self, scope, prompt, inputs, placeholders):
            self.new = json.loads(placeholders["{{new_card}}"])
            self.old = json.loads(placeholders["{{candidates}}"])
            assert "topics" in prompt
            return super().write(scope, prompt, inputs, placeholders)

    plan = plan_with("X")
    plan["topic_context"] = {"C": {"topic_name": "合同", "topic_summary": "法律文书"}}
    for a in plan["assignments"]:
        a["topic"]["topic_name"] = "开发文档"
        a["topic"]["topic_summary"] = "处理导出故障"
        a["topic"]["experiences"][0]["topic_ids"] = ["C"]
        a["episodes"][0]["episode_summary"] = "编辑开发文档"
        a["episodes"][0]["drafts"][0]["quote"] = "故障排查 token=hidden"
        if topicless:
            a["topicless"] = True
    hub = ContextHub(lambda ids: [action("X")])
    prepare_merge(hub, plan)
    for draft in [hub.judgment["new"], hub.new]:
        assert draft["episode_summary"] == "编辑开发文档"
        assert "故障排查" in draft["source_excerpt"] and "hidden" not in draft["source_excerpt"]
        assert len(draft["topics"]) == (0 if topicless else 2)
    for old in [hub.judgment["candidates"][0], hub.old[0]]:
        assert {"id": "C", "title": "合同", "summary": "法律文书"} in old["topics"]
        assert len(old["topics"]) == (1 if topicless else 3)


def matching_plan(*ids):
    plan = plan_with(*ids)
    for assignment in plan["assignments"]:
        for row in assignment["topic"]["experiences"]:
            row["card"]["problem"] = "连接超时"
    return plan


def test_modify_count_is_per_target_and_excludes_confirmations():
    result = prepared(matching_plan("X", "Y"), change(why="池已满"), action("Y"))
    item = result["draft_entries"]["draft"]
    assert item["modifications"] == {"X": "X"}
    edit = item["experience_actions"]["X"]
    assert edit["expected_version"] == 1
    assert edit["patch"] == {"why": "池已满"}
    assert edit["before"]["why"] is None
    assert item["experience_actions"]["Y"]["action"] == "confirm"


@pytest.mark.parametrize("touch", ["why", "failed_attempt", "apply_steps"])
def test_replay_only_regenerates_touched_patch_or_changed_context(touch):
    plan = matching_plan("X", "Y")
    result = prepared(plan, change(why="池已满"), action("Y"))
    edit = result["draft_entries"]["draft"]["experience_actions"]["X"]
    for assignment in plan["assignments"]:
        x = assignment["topic"]["experiences"][0]
        x["version"] += 1
        x["card"][touch] = "其他修改"
        assignment["episodes"][0]["drafts"][0].update(
            retry_entry_ids=["X"], experience_actions={"X": edit}, committed_entry_ids=["Y"]
        )
    hub = Hub(lambda ids: [change(why="修复")])
    retry = prepare_merge(hub, plan)
    changed = retry["topics"][0]["topic"]["experiences"][0]
    assert changed["version"] == 3
    if touch == "failed_attempt":
        assert hub.batches == hub.seen == []
        assert changed["card"][touch] == "其他修改"
        assert changed["card"]["why"] == "池已满"
    else:
        assert hub.batches == [["X"]]
        assert changed["card"]["why"] == "修复"


def test_confirming_specific_fields_validates_the_fields_and_original_values():
    reply = {**action("X"), "confirmed_fields": ["apply_steps"]}
    result = prepared(matching_plan("X"), reply)
    confirmations = result["draft_entries"]["draft"]["experience_actions"]
    assert confirmations["X"]["before"] == {"apply_steps": "检查连接池"}
    result = prepared(matching_plan("X"), {**action("X"), "confirmed_fields": ["unsafe"]})
    assert_draft_dropped(result)


@pytest.mark.parametrize("op", ["confirm", "update"])
def test_historical_operations_never_replace_the_current_experience(op):
    import json

    plan = matching_plan("X")
    for a in plan["assignments"]:
        a["episodes"][0]["drafts"][0]["quote"] = "只针对历史版本 X@0 作确认或修订"
        row = a["topic"]["experiences"][0]
        row.update(
            version=2,
            history=[
                {
                    "version": 1,
                    "card": {**change()["card"], "apply_steps": "旧方法"},
                    "time": row["time"],
                    "revision_id": "X@0",
                    "source_count": 0,
                }
            ],
        )
    reply = action("X") if op == "confirm" else change(apply_steps="旧方法修订")
    reply["target_revision_id"] = "X@0"

    class Historical(Hub):
        def write(self, scope, prompt, inputs, placeholders):
            (old,) = json.loads(placeholders["{{candidates}}"])
            assert old["revision_id"] == "X@0"
            assert old["apply_steps"] == "旧方法"
            assert "history" not in old
            assert "target_revision_id" in prompt
            return super().write(scope, prompt, inputs, placeholders)

    result = prepare_merge(Historical(lambda ids: [reply]), plan)
    row = result["topics"][0]["topic"]["experiences"][0]
    assert row["revision_id"] == "X@1" and row["version"] == 2
    assert row["card"]["apply_steps"] == "检查连接池" and not row["sources"]
    first, revision = row["history"]
    assert first["card"]["apply_steps"] == "旧方法"
    assert revision["parent_revision_id"] == "X@0"
    assert revision["source"]["action"] == op
    assert revision["version"] == (1 if op == "confirm" else 2)
    assert revision["card"]["apply_steps"] == ("旧方法" if op == "confirm" else "旧方法修订")


def test_unknown_historical_confirmation_is_retried_and_dropped():
    hub = Hub(lambda ids: [{**action("X"), "target_revision_id": "X@17"}])
    result = prepare_merge(hub, matching_plan("X"))
    assert hub.batches == [["X"], ["X"]]
    assert_draft_dropped(result)


@pytest.mark.parametrize("missing", [None, "", "  ", "absent"])
def test_untyped_experience_edit_defaults_to_native_update(missing):
    reply = change(why="补充")
    if missing == "absent":
        del reply["action"]
    else:
        reply["action"] = missing
    hub = Hub(lambda ids: [reply])
    changes = prepare_merge(hub, matching_plan("X"))
    assert hub.batches == [["X"]]
    assert changes["draft_entries"]["draft"]["modifications"] == {"X": "X"}


@pytest.mark.parametrize("others", [(), ("Y",)])
def test_retry_skips_removed_target_without_resurrecting_or_blocking_others(others):
    plan = matching_plan(*others)
    for a in plan["assignments"]:
        a["episodes"][0]["drafts"][0].update(
            retry_entry_ids=["X", *others], required_entry_ids=["X", *others]
        )
    hub = Hub(lambda ids: [change("Y", why="补充")])
    changes = prepare_merge(hub, plan)
    assert hub.batches == ([["Y"]] if others else [])
    assert changes["draft_entries"]["draft"]["entries"] == list(others)
    assert not any(edit["append"]["experiences"] for edit in changes["topics"])


def test_retry_log_distinguishes_reuse_from_actual_model_calls():
    from unittest.mock import patch

    from memos.project_memory.entry_checkpoint import checkpoints

    plan = matching_plan("X", "Y")
    edits = prepared(plan, change("X", why="补充"), change("Y", why="补充"))["draft_entries"][
        "draft"
    ]["experience_actions"]
    for a in plan["assignments"]:
        a["episodes"][0]["drafts"][0].update(retry_entry_ids=["X", "Y"], experience_actions=edits)
        for row in a["topic"]["experiences"]:
            row["version"] += 1
            if row["id"] == "Y":
                row["card"]["why"] = "更新"
    hub = Hub(lambda ids: [change("Y", why="修订")])
    with (
        patch("memos.project_memory.merge_experience.logger.info") as info,
        checkpoints({}, lambda delta: None),
    ):
        prepare_merge(hub, plan)
        prepare_merge(hub, plan)
    assert hub.batches == [["Y"]]
    records = [c.args[0] % c.args[1:] for c in info.call_args_list]
    assert records.count("s4_modify_model_retry entry_type=experience draft_id=draft target=Y") == 1
    assert records.count("s4_modify_reuse entry_type=experience draft_id=draft target=X") == 2


def _revision_plan(source):
    plan = matching_plan("X")
    for assign in plan["assignments"]:
        topic = assign["topic"]
        topic["timeline"] = [
            {"content": f"发布 {i}", "chat_time": f"2026-11-{10 + i}T00:00:00Z"} for i in range(8)
        ]
        topic["experiences"][0].update(
            version=9,
            history=[
                {
                    "version": i + 1,
                    "revision_id": f"X@{i}",
                    "time": f"2026-10-{10 + i}T00:00:00Z",
                    "card": {**change()["card"], "apply_steps": f"曾用做法 {i}"},
                }
                for i in range(8)
            ],
        )
        assign["episodes"][0]["drafts"][0]["quote"] = source
    return plan


@pytest.mark.parametrize(
    "source,ordinal",
    [
        ("检查连接池，并补充超时处理", None),
        ("文档提到了曾用做法 0，请补充现在的检查方法", None),
        ("只核验 X@0 这张卡", 0),
        ("确认旧版的「曾用做法 1」", 1),
        ("确认 2026-10-12 的历史版本", 2),
        ("Verify the previous version.", 7),
    ],
)
def test_only_one_addressed_experience_and_its_topic_updates_reach_both_calls(
    source, ordinal, monkeypatch
):
    import json

    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_TOPIC_TIMELINE_LIMIT", "5")
    seen = []

    class Context(Hub):
        def judge(self, scope, state, questions):
            seen.append(state["candidates"][0])
            return super().judge(scope, state, questions)

        def write(self, scope, prompt, inputs, placeholders):
            (item,) = json.loads(placeholders["{{candidates}}"])
            seen.append(item)
            return super().write(scope, prompt, inputs, placeholders)

    result = prepare_merge(Context(lambda ids: [action("X")]), _revision_plan(source))
    assert len(seen) == 2
    for item in seen:
        assert "history" not in item
        assert "sources" not in item
        assert item["apply_steps"] == ("检查连接池" if ordinal is None else f"曾用做法 {ordinal}")
        assert item["revision_id"] == f"X@{8 if ordinal is None else ordinal}"
        assert {topic["id"] for topic in item["topics"]} == {"A", "B"}
        assert all(
            topic["timeline"] == [f"发布 {i}" for i in range(7, 2, -1)] for topic in item["topics"]
        )
    receipt = result["draft_entries"]["draft"]["experience_actions"]["X"]
    assert receipt["target_revision_id"] == (None if ordinal is None else f"X@{ordinal}")


@pytest.mark.parametrize("op", ["confirm", "update"])
def test_model_cannot_address_a_hidden_or_different_revision(op):
    reply = action("X") if op == "confirm" else change(why="补充")
    reply["target_revision_id"] = "X@1"
    for source in ["检查连接池", "确认历史版本 X@0"]:
        result = prepared(_revision_plan(source), reply)
        assert_draft_dropped(result)


def test_missing_explicit_revision_cannot_redirect_to_current():
    hub = Hub(lambda ids: [action("X")])
    result = prepare_merge(hub, _revision_plan("请确认 X@17"))
    assert_draft_inserted(result)
    assert not hub.batches


@pytest.mark.parametrize(
    "source",
    [
        "旧版客户端导出会超时，修正当前方法。",
        "上一版软件已停用，请修改当前经验。",
        "The previous version of Chrome fails. Update the current method.",
    ],
)
def test_mentioning_an_old_product_does_not_request_a_historical_edit(source):
    result = prepared(_revision_plan(source), action("X"))
    edit = result["draft_entries"]["draft"]["experience_actions"]["X"]
    assert edit["target_revision_id"] is None


def test_echoing_the_current_id_does_not_pin_an_unqualified_edit():
    result = prepared(
        _revision_plan("请补充检查步骤"), {**change(why="补充"), "target_revision_id": "X@8"}
    )
    edit = result["draft_entries"]["draft"]["experience_actions"]["X"]
    assert edit["target_revision_id"] is None


def test_ambiguous_or_missing_explicit_reference_is_not_applied_to_newer_version():
    plan = _revision_plan("确认历史版本的「曾用做法 1」")
    for a in plan["assignments"]:
        a["topic"]["experiences"][0]["history"][3]["card"]["apply_steps"] = "曾用做法 1"
    result = prepared(plan, action("X"))
    assert_draft_inserted(result)


def test_merged_checkpoint_does_not_depend_on_hidden_history():
    from memos.project_memory.entry_checkpoint import checkpoints

    plan = _revision_plan("请补充检查步骤")
    hub = Hub(lambda ids: [change(why="补充")])
    with checkpoints({}, lambda delta: None):
        prepare_merge(hub, plan)
        for a in plan["assignments"]:
            old = a["topic"]["experiences"][0]["history"][0]
            old["card"]["why"] = "历史证据补充"
        prepare_merge(hub, plan)
    assert hub.batches == [["X"]]


def test_retry_omitting_one_rewrite_does_not_substitute_the_original_draft(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", "2")
    replies = iter(
        [
            [action("X", "update"), action("Y", "update")],
            [{"target_id": "X", "card": {"why": "X fixed"}}],
            [{"target_id": "Y", "card": {"why": "Y fixed"}}],
        ]
    )
    hub = Hub(lambda ids: next(replies))
    result = prepare_merge(hub, matching_plan("X", "Y"))
    assert hub.batches == [["X", "Y"], ["X", "Y"], ["Y"]]
    assert [r["card"]["why"] for r in result["topics"][0]["topic"]["experiences"]] == [
        "X fixed",
        "Y fixed",
    ]


def test_experience_rewrite_needs_only_target_and_text_after_invalid_card():
    import json

    class RepairHub(Hub):
        def write(self, scope, prompt, inputs, placeholders):
            self.new = json.loads(placeholders["{{new_card}}"])
            return super().write(scope, prompt, inputs, placeholders)

    first = {**action("X", "update"), "card": {"task": "导出超时"}}
    rewrite = {
        "target_id": "X",
        "card": {
            "apply_steps": "先查连接池上限，再检查等待时间",
            "why": "连接池已满",
            "confidence": 1,
            "status": "verified",
            "anchors": ["invented.py"],
        },
    }
    responses = iter([[first, action("Y")], [rewrite]])
    hub = RepairHub(lambda _: next(responses))
    result = prepare_merge(hub, matching_plan("X", "Y"))
    assert result["draft_entries"]["draft"]["entries"] == ["X", "Y"]
    assert hub.batches == [["X", "Y"], ["X"]]
    assert hub.new["full_rewrites"] == {"X": "update"}
    x, y = result["topics"][0]["topic"]["experiences"]
    assert x["card"]["apply_steps"] == rewrite["card"]["apply_steps"]
    assert x["card"]["problem"] == "连接超时"
    assert x["card"]["why"] == "连接池已满"
    assert x["version"] == 2 and x["history"][0]["card"]["apply_steps"] == "检查连接池"
    assert x["exp_status"] == "candidate" and x["confidence"] < 1
    assert not x["card"]["anchors"]
    assert y["version"] == 1 and len(y["sources"]) == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"target_id": "unknown"},
        {"target_revision_id": "X@17"},
        {"topic_ids": ["outside"]},
        {"card": {"anchors": ["invented"], "confidence": 1}},
    ],
)
def test_unusable_rewrite_never_overwrites_the_original_valid_target(bad):
    replies = iter(
        [[action("X", "update")], [{"target_id": "X", "card": {"apply_steps": "changed"}, **bad}]]
    )
    result = prepare_merge(Hub(lambda _: next(replies)), matching_plan("X"))
    assert_draft_dropped(result)


def test_rewrite_cannot_turn_a_selected_update_into_an_add():
    replies = iter([[action("X", "update")], [action(None, "add")]])
    result = prepare_merge(Hub(lambda _: next(replies)), matching_plan("X"))
    assert_draft_dropped(result)


def test_rewrite_keeps_pinned_action_after_a_second_invalid_response(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", "2")
    plan = _revision_plan("请修订历史经验 X@1")
    for assignment in plan["assignments"]:
        assignment["episodes"][0]["drafts"][0]["card"].update(
            validation_witnessed=True, status="verified", signal="test", validation="ok"
        )
    replies = iter(
        [
            [action("X", "refute")],
            [action("X", "refute")],
            [{"target_id": "X", "card": {"apply_steps": "历史做法有误"}}],
        ]
    )
    result = prepare_merge(Hub(lambda _: next(replies)), plan)
    row = result["topics"][0]["topic"]["experiences"][0]
    assert row["card"]["apply_steps"] == "检查连接池"
    assert row["history"][-1]["parent_revision_id"] == "X@1"
    assert row["history"][-1]["source"]["action"] == "refute"
    assert row["history"][-1]["card"]["apply_steps"] == "历史做法有误"


def test_rewrite_can_repeat_the_same_topic_ids_in_a_different_order():
    first = {**action("X", "update"), "topic_ids": ["B", "A"]}
    retry = {"target_id": "X", "topic_ids": ["A", "B"], "card": {"apply_steps": "changed"}}
    replies = iter([[first], [retry]])
    result = prepare_merge(Hub(lambda _: next(replies)), matching_plan("X"))
    assert result["draft_entries"]["draft"]["entries"] == ["X"]
