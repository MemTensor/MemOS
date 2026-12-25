"""Membership, evidence and revision semantics of the S4 Experience writer."""

from copy import deepcopy

import pytest

from memos.project_memory.add_merge import prepare_merge
from tests.project_memory.test_experience_batches import Hub, action, plan_with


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
    assert hub.batches == [["X", "Y"]]
    assert change_set["draft_entries"]["draft"]["entries"] == ["Y"]
    assert not any(e["append"]["experiences"] for e in change_set["topics"])


@pytest.mark.parametrize(("limit", "calls"), [(0, 1), (1, 2), (2, 3)])
def test_bad_modify_only_retries_its_target_and_drops_it(monkeypatch, limit, calls):
    from unittest.mock import patch

    monkeypatch.setenv("PROJECT_MEMORY_ADD_S4_INVALID_ACTION_RETRIES", str(limit))
    hub = Hub(lambda ids: [action("X", "update"), *([action("Y")] if "Y" in ids else [])])
    with patch("memos.project_memory.merge_experience.logger.warning") as warning:
        result = prepare_merge(hub, plan_with("X", "Y"))
    assert warning.call_count == 1
    assert hub.batches == [["X", "Y"]] + [["X"]] * (calls - 1)
    assert result["draft_entries"]["draft"]["entries"] == ["Y"]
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
    assert result["draft_entries"]["draft"]["dropped"]


@pytest.mark.parametrize("op", ["confirm", "update"])
def test_historical_operations_never_replace_the_current_experience(op):
    import json

    plan = matching_plan("X")
    for a in plan["assignments"]:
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
            assert old["revision_id"] == "X@1"
            assert old["history"][0]["revision_id"] == "X@0"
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


def test_unknown_historical_confirmation_drops_without_fallback():
    hub = Hub(lambda ids: [{**action("X"), "target_revision_id": "X@17"}])
    result = prepare_merge(hub, matching_plan("X"))
    assert hub.batches == [["X"]]
    assert result["draft_entries"]["draft"]["dropped"]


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
