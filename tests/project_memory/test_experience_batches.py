"""Experience-only contract for shared S4 writes and batched decisions."""

import json

from copy import deepcopy
from threading import Barrier
from types import SimpleNamespace

import pytest

from memos.project_dbs.postgres_writer import stable_entry_id
from memos.project_memory.add_merge import prepare_merge
from memos.project_memory.extract import experience
from memos.project_memory.judge import LLMBackend, ModelError, ModelOutputError, ModelRequestError
from tests.project_memory.test_add_merge import _card_row, _experience_plan


def action(target=None, op="confirm"):
    return {"action": op, "target_id": target, "card": None, "reason": "same evidence"}


class Hub:
    def __init__(self, respond):
        self.respond = respond
        self.seen = []
        self.batches = []

    def judge(self, scope, state, questions):
        if scope == "exp.relevant":
            self.seen.append([row["id"] for row in state["candidates"]])
        return {
            key: SimpleNamespace(value="no" if key == "same:excluded" else "yes")
            for key in questions
        }

    def write(self, scope, prompt, inputs, placeholders):
        assert scope == "exp.merge"
        ids = [item["id"] for item in json.loads(placeholders["{{candidates}}"])]
        self.batches.append(ids)
        return self.respond(ids)


def plan_with(*ids):
    plan = _experience_plan()
    a = plan["assignments"][0]
    a["topic"].update(id="A", experiences=[_card_row(i, "导出超时", "检查连接池") for i in ids])
    b = deepcopy(a)
    b["topic"]["id"] = "B"
    b["topic"]["experiences"] = b["topic"]["experiences"][:1]
    plan["assignments"].append(b)
    # These S4 tests exercise an explicitly shared experience selected by S3.
    plan["entry_routes"] = {"draft": ["A", "B"]}
    return plan


def test_revised_experience_prompt():
    prompt = experience.prompt({"experience_limit": "123"})
    assert "Limit content to 123 units" in prompt
    assert "Combine retries, corrections and retests of the same problem" in prompt
    assert prompt.count("## Output\n") == 1 and "{inputs}" in prompt


def test_only_experience_merge_parses_arrays():
    model = SimpleNamespace(generate=lambda _: json.dumps([action("X"), action("Y")]))
    llm = LLMBackend(model, retries=0)
    assert llm.generate("exp.merge", "prompt", None) == [action("X"), action("Y")]
    with pytest.raises(ModelError, match="one complete Decision JSON object"):
        llm.generate("dec.status", "prompt", None)


def test_parallel_batches_after_one_prefilter_and_one_write_per_shared_card():
    ids = [str(i) for i in range(22)]
    plan = plan_with(*ids, "excluded")
    barrier = Barrier(3, timeout=5)

    def respond(batch):
        barrier.wait()
        return [action(i) for i in batch] if "0" in batch else [action(None, "add")]

    hub = Hub(respond)
    changes = prepare_merge(hub, plan)
    assert hub.seen == [[*ids, "excluded"]]
    assert sorted(map(len, hub.batches)) == [2, 10, 10]
    assert len(changes["draft_entries"]["draft"]["entries"]) == 10
    assert {card["id"] for edit in changes["topics"] for card in edit["topic"]["experiences"]} == {
        *ids,
        "excluded",
    }


def test_no_candidate_one_stable_shared_insert():
    hub = Hub(lambda ids: pytest.fail("no candidates"))
    changes = prepare_merge(hub, plan_with("excluded"))
    new_id = stable_entry_id("experience", "draft")
    rows = [item for edit in changes["topics"] for item in edit["append"]["experiences"]]
    assert [(row["id"], row["topic_ids"]) for row in rows] == [(new_id, ["A", "B"])]


@pytest.mark.parametrize("setting", [None, "true", "1"])
def test_experience_prefilter_enabled(monkeypatch, setting):
    key = "PROJECT_MEMORY_EXPERIENCE_PREFILTER"
    if setting is None:
        monkeypatch.delenv(key, raising=False)
    else:
        monkeypatch.setenv(key, setting)
    hub = Hub(lambda ids: [action(i) for i in ids])
    prepare_merge(hub, plan_with("X", "excluded"))
    assert hub.seen == [["X", "excluded"]]
    assert hub.batches == [["X"]]


def test_prefilter_questions_cover_improvements_and_counterexamples(monkeypatch):
    from unittest.mock import Mock

    monkeypatch.setenv("PROJECT_MEMORY_EXPERIENCE_PREFILTER", "true")
    hub = Hub(lambda ids: [action(i) for i in ids])
    hub.judge = Mock(wraps=hub.judge)
    prepare_merge(hub, plan_with("X", "Y"))
    hub.judge.assert_called_once()
    scope, _, questions = hub.judge.call_args.args
    assert scope == "exp.relevant"
    for cid in ("X", "Y"):
        spec = questions[f"same:{cid}"]
        assert spec["type"] == "noul"
        question = spec["question"]
        assert f"`{cid}`" in question and "potential update" in question
        assert (
            "extends, refines, improves or corrects" in question
            and "refute the existing practice" in question
        )
        assert "answer yes" in question and "answer no" in question
        assert "unsure" not in question


@pytest.mark.parametrize("setting", ["false", "0"])
def test_disabled_prefilter_keeps_all_batches_without_judge(monkeypatch, setting):
    from unittest.mock import Mock

    monkeypatch.setenv("PROJECT_MEMORY_EXPERIENCE_PREFILTER", setting)
    proposal = action("excluded", "update")
    proposal["card"] = {
        "task": "导出超时",
        "problem": "连接池不足",
        "apply_steps": "先查连接池上限",
        "validation": None,
        "failed_attempt": None,
        "apply_conditions": None,
        "why": None,
    }
    hub = Hub(lambda ids: [proposal] if "excluded" in ids else [action(None, "add")])
    hub.judge = Mock(wraps=hub.judge)
    ids = ["excluded", *map(str, range(10))]
    result = prepare_merge(hub, plan_with(*ids))
    assert sorted(hub.batches) == sorted([ids[:10], ids[10:]])
    hub.judge.assert_not_called()
    assert result["draft_entries"]["draft"]["entries"] == ["excluded"]


def test_invalid_experience_prefilter_setting(monkeypatch):
    monkeypatch.setenv("PROJECT_MEMORY_EXPERIENCE_PREFILTER", "invalid")
    with pytest.raises(ValueError, match="PROJECT_MEMORY_EXPERIENCE_PREFILTER"):
        prepare_merge(Hub(lambda ids: [action("X")]), plan_with("X"))


def test_bad_batch_only_retries_itself(caplog):
    caplog.set_level("INFO")

    def respond(ids):
        if len(ids) == 1:
            if hub.batches.count(ids) == 1:
                return [action("out-of-batch", "update")]
            return [action(ids[0])]
        return [action(None, "add")]

    hub = Hub(respond)
    change = prepare_merge(hub, plan_with(*map(str, range(11))))
    assert sorted(map(len, hub.batches)) == [1, 1, 10]
    (issue,) = [r.message for r in caplog.records if "event=model_issue" in r.message]
    assert "scope=exp.merge" in issue and "action=retry" in issue and "category=validation" in issue
    assert "index=1" in issue and "count=1" in issue and "out-of-batch" not in caplog.text
    assert change["draft_entries"]["draft"]["entries"] == ["10"]


def assert_draft_inserted(result):
    new_id = stable_entry_id("experience", "draft")
    assert result["draft_entries"]["draft"]["entries"] == [new_id]
    (row,) = [r for t in result["topics"] for r in t["append"]["experiences"]]
    assert row["id"] == new_id and row["card"]["apply_steps"] == "先查连接池上限"


def assert_draft_dropped(result):
    receipt = result["draft_entries"]["draft"]
    assert receipt["dropped"] and receipt["entries"] == []
    assert not any(t["append"]["experiences"] for t in result["topics"])
    for topic in result["topics"]:
        assert topic["basis"]["experiences"] == topic["topic"]["experiences"]


@pytest.mark.parametrize("bad", [[], {}, [{"action": "update"}], [action("unknown")]])
def test_invalid_batch_never_inserts_an_unmatched_draft(bad):
    hub = Hub(lambda _: bad)
    result = prepare_merge(hub, plan_with("X"))
    assert hub.batches == [["X"], ["X"]]
    assert_draft_dropped(result)


@pytest.mark.parametrize("sibling", ["invalid", "miss", "match"])
def test_exhausted_batch_is_not_a_miss_even_on_checkpoint_resume(sibling):
    from memos.project_memory.entry_checkpoint import checkpoints

    def respond(ids):
        if len(ids) == 1 and sibling != "invalid":
            return [action(None, "add") if sibling == "miss" else action(ids[0])]
        raise ModelOutputError("unparseable")

    hub = Hub(respond)
    saved = {}
    plan = plan_with(*map(str, range(11)))
    for _ in range(2):
        with checkpoints(saved, saved.update):
            result = prepare_merge(hub, deepcopy(plan))
        if sibling == "match":
            assert result["draft_entries"]["draft"]["entries"] == ["10"]
            assert not any(t["append"]["experiences"] for t in result["topics"])
        else:
            assert_draft_dropped(result)
        assert sorted(map(len, hub.batches)) == (
            [1, 1, 10, 10] if sibling == "invalid" else [1, 10, 10]
        )


@pytest.mark.parametrize("recover", ["add", "confirm"])
def test_unparseable_output_retries_before_accepting_a_valid_action(recover):
    def respond(ids):
        if len(hub.batches) == 1:
            raise ModelOutputError("private-response")
        return [action(None, "add") if recover == "add" else action(ids[0])]

    hub = Hub(respond)
    result = prepare_merge(hub, plan_with("X"))
    assert hub.batches == [["X"], ["X"]]
    if recover == "add":
        assert_draft_inserted(result)
    else:
        assert result["draft_entries"]["draft"]["entries"] == ["X"]


def test_failed_request_propagates_with_batch_context_only(caplog):
    def unavailable(_):
        raise ModelRequestError("private-response")

    hub = Hub(unavailable)
    with caplog.at_level("INFO"), pytest.raises(ModelRequestError):
        prepare_merge(hub, plan_with("private-card"))
    assert len(hub.batches) == 1
    (issue,) = [r.message for r in caplog.records if "event=model_issue" in r.message]
    assert "scope=exp.merge" in issue and "category=request" in issue
    assert "action=propagate" in issue and "index=0" in issue and "count=1" in issue
    assert "private-" not in caplog.text


@pytest.mark.parametrize("op", ["confirm", "update"])
def test_rejected_actions_report_actual_attempts_without_card_ids(op, caplog):
    hub = Hub(lambda _: [action("private-wrong", op)])
    with caplog.at_level("INFO"):
        change = prepare_merge(hub, plan_with("private-card"))
    assert_draft_dropped(change)
    issues = [r.message for r in caplog.records if "event=model_issue" in r.message]
    assert len(issues) == len(hub.batches) == 2
    assert "action=skip" in issues[-1] and "call_attempt=2" in issues[-1]
    assert "action=retry" in issues[0] and "call_attempt=1" in issues[0]
    assert "private-" not in caplog.text


def test_duplicate_confirmation_is_applied_once():
    hub = Hub(lambda _: [action("X"), action("X")])
    result = prepare_merge(hub, plan_with("X"))
    assert hub.batches == [["X"]]
    assert len(result["topics"][0]["topic"]["experiences"][0]["sources"]) == 1


def test_confirmation_keeps_manual_experience_text():
    plan = plan_with("X")
    for assignment in plan["assignments"]:
        assignment["topic"]["experiences"][0]["manual_content"] = "Edited summary"
    result = prepare_merge(Hub(lambda _: [action("X")]), plan)
    saved = result["topics"][0]["topic"]["experiences"][0]
    assert saved["sources"] and saved["manual_content"] == "Edited summary"


def test_multiple_oppositions_keep_both_records_and_only_one_new_card():
    plan = plan_with("X", "Y")
    for assignment in plan["assignments"]:
        for item in assignment["topic"]["experiences"]:
            item.update(row_version=7, exp_status="verified")
    changes = prepare_merge(Hub(lambda ids: [action(i, "add") for i in ids]), plan)
    new_id = stable_entry_id("experience", "draft")
    rows = changes["topics"][0]["topic"]["experiences"]
    assert len(rows) == 3
    for old in rows[:2]:
        assert old["row_version"] == 7 and old["sources"][-1]["opposed_by"] == new_id
    assert rows[-1]["id"] == new_id and rows[-1]["exp_status"] == "candidate"


def test_topic_scope_is_applied_before_ranking_for_all_channels():
    from memos.project_memory.entry_recall import recall_entries
    from tests.project_memory.test_entry_recall import Cursor

    for group in ("assigned", "other"):
        cur = Cursor()
        recall_entries(
            cur,
            schema="s",
            space_id="space",
            draft={"kind": "experience", "content": "pool"},
            topic_ids=["A", "B"],
            episode={"anchor_keys": ["path:test"]},
            query_vector=[],
            experience_scope=group,
        )
        assert len(cur.statements) == (4 if group == "assigned" else 3)
        for sql, params in cur.statements:
            assert "entry_type = 'experience'" in sql
            assert "topic_ids &&" in sql and ["A", "B"] in params
            assert ("NOT (topic_ids &&" in sql) == (group == "other")


def test_retry_revisits_only_failed_card():
    from memos.project_memory.add_queue.steps.entries import _mark_committed

    plan = plan_with("X", "Y")
    _mark_committed(
        plan, {"draft"}, {"draft": {"kind": "experience", "entries": ["X", "Y"]}}, {"Y"}
    )
    hub = Hub(lambda ids: [action(i) for i in ids])
    prepare_merge(hub, plan)
    assert hub.seen == [["Y"]]
    assert hub.batches == [["Y"]]


def test_each_draft_sees_previous_changes_in_time_order():
    plan = plan_with()
    for a in plan["assignments"]:
        ep = a["episodes"][0]
        ep["drafts"].insert(
            0, {**ep["drafts"][0], "draft_id": "later", "chat_time": "2026-11-20T03:02:00Z"}
        )
    hub = Hub(lambda ids: [action(ids[0])])
    result = prepare_merge(hub, plan)
    (row,) = result["topics"][0]["topic"]["experiences"]
    assert hub.seen == [[stable_entry_id("experience", "draft")]]
    assert len(row["sources"]) == 2
    assert (
        result["draft_entries"]["draft"]["entries"] == result["draft_entries"]["later"]["entries"]
    )
    assert result["draft_entries"]["later"]["modifications"] == {}


def test_recalled_old_card_keeps_original_membership_and_citation():
    plan = plan_with()
    old = _card_row("X", "timeout", "inspect")
    old.update(topic_ids=["C", "D"], row_version=3)
    plan["assignments"][0]["recall"] = {"draft": ["X"]}
    plan["recall_topics"] = {
        "C": {"id": "C", "space_id": "space", "version": 2, "experiences": [old]}
    }
    for a in plan["assignments"]:
        a["episodes"][0]["drafts"][0]["citations"] = ["obs"]
        a["topic"]["anchors"] = [{"observation_id": "obs", "binding_id": "b", "path": "db.py"}]
    result = prepare_merge(Hub(lambda ids: [action("X")]), plan)
    assert result["recalled_topic_ids"] == ["C"]
    revised = result["topics"][-1]["topic"]["experiences"][0]
    assert revised["topic_ids"] == ["C", "D"] and revised["row_version"] == 3
    assert revised["citations"] == ["obs"] and "path:b:db.py" in revised["anchor_keys"]


def test_recall_mode_uses_only_ranked_cards_and_other_topic_hits(monkeypatch):
    from memos.project_memory import add_attachment as attach
    from tests.project_memory.test_entry_recall import Cursor

    plan = plan_with("A1", "A2")
    plan["assignments"][1]["topic"]["experiences"] = [_card_row("B1", "t", "p")]
    plan["assignments"][0]["episodes"][0]["drafts"][0]["content"] = "pool"
    monkeypatch.setenv("PROJECT_MEMORY_EXPERIENCE_TOPIC_MODE", "recall")
    calls = []

    def retrieve(*args, **kwargs):
        calls.append((kwargs["experience_scope"], kwargs["topic_ids"]))
        if kwargs["experience_scope"] == "assigned":
            return [{"id": "B1", "topic_ids": ["B"]}]
        return [{"id": "C1", "topic_ids": ["C"]}]

    monkeypatch.setattr(attach, "current_schema", lambda _: "s")
    monkeypatch.setattr(attach, "recall_entries", retrieve)
    monkeypatch.setattr(
        attach,
        "_snapshots",
        lambda *args: {"C": {"id": "C", "experiences": [_card_row("C1", "t", "p")]}},
    )
    attach._attach_recall(Cursor(), plan, {"A": {}, "B": {}}, {}, {})
    hub = Hub(lambda ids: [action(None, "add")])
    result = prepare_merge(hub, plan)
    assert calls == [("assigned", ["A", "B"]), ("other", ["A", "B"])]
    assert hub.seen == [["B1", "C1"]]
    assert result["recalled_topic_ids"] == []


def test_retry_does_not_turn_a_failed_update_into_duplicate_add():
    from memos.project_memory.add_queue.steps.entries import _mark_committed

    plan = plan_with("X", "Y")
    _mark_committed(
        plan, {"draft"}, {"draft": {"kind": "experience", "entries": ["X", "Y"]}}, {"Y"}
    )
    result = prepare_merge(Hub(lambda _: [action(None, "add")]), plan)
    assert not any(edit["append"]["experiences"] for edit in result["topics"])


def test_staged_episode_receipt_ignores_recalled_topics_and_retains_both_assignments():
    from unittest.mock import Mock

    from memos.project_memory.add_commit import _receipt_moved

    cur = Mock()
    changes = {
        "topics": [{"topic": {"id": tid}, "episode_ids": ["staged"]} for tid in ("A", "B", "C")],
        "recalled_topic_ids": ["C"],
    }
    _receipt_moved(cur, changes, {k: k for k in "ABC"}, None, None)
    receipts = [
        params for ((sql, params), _) in cur.execute.call_args_list if "UPDATE add_jobs" in sql
    ]
    assert receipts == [(["A", "B"], None, ["staged"])]


def test_recall_mode_keeps_top_twelve_when_earlier_draft_adds_card():
    plan = plan_with(*map(str, range(12)))
    plan["experience_mode"] = "recall"
    for assign in plan["assignments"]:
        d = assign["episodes"][0]["drafts"][0]
        assign["episodes"][0]["drafts"].append(
            {**d, "draft_id": "later", "chat_time": "2026-11-20T01:00:00Z"}
        )
        assign["recall"] = {"later": list(map(str, range(12)))}
    hub = Hub(lambda ids: [action(None, "add")])
    prepare_merge(hub, plan)
    assert len(hub.seen) == 1 and len(hub.seen[0]) == 12
    assert stable_entry_id("experience", "draft") in hub.seen[0]


def test_moved_episode_waits_for_failed_experience_commit():
    from unittest.mock import Mock

    from memos.project_memory.add_commit import _receipt_moved

    cur = Mock()
    changes = {
        "topics": [{"topic": {"id": "A"}, "episode_ids": ["moved"]}],
        "draft_entries": {
            "d": {"kind": "experience", "episode_id": "moved", "entries": ["X", "Y"]}
        },
    }
    _receipt_moved(cur, changes, {"A": "A"}, None, None, [{"entry_ids": ["Y"]}])
    cur.execute.assert_not_called()


def test_shared_card_cannot_add_membership_outside_s3_assignment():
    from unittest.mock import Mock

    from memos.project_memory.add_commit import EpisodeFenceError, _bound_episodes

    plan = plan_with()
    plan["attachment"] = {"created_topic_ids": []}
    changes = prepare_merge(None, plan)
    changes["topics"][0]["append"]["experiences"][0]["topic_ids"].append("outside")
    with pytest.raises(EpisodeFenceError, match="assignment"):
        _bound_episodes(Mock(), changes, plan)


def test_guarded_update_and_match_in_one_batch_still_create_one_pending_card():
    plan = plan_with("X", "Y")
    old = plan["assignments"][0]["topic"]["experiences"][0]
    old["exp_status"] = "verified"
    proposal = action("X", "update")
    proposal["card"] = {
        "task": "pool",
        "problem": "timeout",
        "apply_steps": "unverified change",
        "validation": None,
        "failed_attempt": None,
        "apply_conditions": None,
        "why": None,
    }
    result = prepare_merge(Hub(lambda ids: [proposal, action("Y")]), plan)
    first, second, new = result["topics"][0]["topic"]["experiences"]
    assert old["card"].items() <= first["card"].items()
    assert first["sources"] == old["sources"]
    assert second["sources"][-1]["action"] == "confirm"
    assert new["exp_status"] == "candidate"


def test_repair_confirmation_of_missing_field_without_replaying_sibling():
    replies = iter([[{**action("X"), "confirmed_fields": ["why"]}, action("Y")], [action("X")]])
    hub = Hub(lambda ids: next(replies))
    changes = prepare_merge(hub, plan_with("X", "Y"))
    assert hub.batches == [["X", "Y"], ["X"]]
    assert changes["draft_entries"]["draft"]["entries"] == ["X", "Y"]
    assert [len(r["sources"]) for r in changes["topics"][0]["topic"]["experiences"]] == [1, 1]


def test_update_keeps_null_fields_and_archives_previous_why():
    plan = _experience_plan()
    topic = plan["assignments"][0]["topic"]
    old = topic["experiences"][0]
    old["card"].update(apply_conditions="高并发", why="旧原因", anchors=["pool.py"])
    proposal = action(old["id"], "update")
    proposal["card"] = {
        "task": "导出超时",
        "problem": "连接池不足",
        "apply_steps": "1. 查连接池上限",
        "apply_conditions": None,
        "failed_attempt": None,
        "why": "等待连接超时",
        "validation": None,
    }
    changes = prepare_merge(Hub(lambda ids: [proposal]), plan)
    (saved,) = changes["topics"][0]["topic"]["experiences"]
    assert saved["card"] == {
        **proposal["card"],
        "apply_conditions": "高并发",
        "anchors": ["pool.py"],
    }
    assert saved["history"][-1]["card"]["why"] == "旧原因"


@pytest.mark.parametrize("field", ["anchors", "status", "signal", "confidence"])
def test_s4_rejects_model_written_system_fields(field):
    from memos.project_memory.merge_experience import _validate_action

    proposal = action("X", "update")
    proposal["card"] = {
        "task": "导出订单",
        "problem": "失败",
        "apply_steps": "1. 分批导出",
        "apply_conditions": None,
        "failed_attempt": None,
        "why": None,
        "validation": None,
    }
    _validate_action(proposal)
    proposal["card"][field] = []
    with pytest.raises(ModelError):
        _validate_action(proposal)


def test_weak_update_can_add_a_boundary_but_cannot_replace_verified_evidence():
    from memos.project_memory.experience import guard
    from memos.project_memory.types import ExperienceCard

    old = ExperienceCard(
        task="导出订单",
        problem="超时",
        apply_conditions="10 万条",
        apply_steps="1. 一次导出",
        validation="10 万条测试通过",
        signal="test",
        exp_status="verified",
    )
    failed = ExperienceCard(
        task=old.task,
        problem=old.problem,
        failed_attempt="100 万条超时",
        apply_steps="1. 避免一次导出",
        signal="test",
        exp_status="failed_attempt",
    )
    boundary = {"apply_conditions": "限 10 万条", "failed_attempt": failed.failed_attempt}
    assert guard("update", failed, old, boundary)[0] == "update"
    assert guard("update", failed, old, {**boundary, "validation": "100 万条超时"})[0] == "add"
    assert guard("update", failed, old, {**boundary, "why": "猜测"})[0] == "add"


@pytest.mark.parametrize("witnessed", [True, False])
def test_replayed_failure_only_draft_cannot_refute_a_verified_card(witnessed):
    plan = _experience_plan("100 万条订单一次导出时内存耗尽")
    assignment = plan["assignments"][0]
    old = assignment["topic"]["experiences"][0]
    old.update(exp_status="verified", signal="test")
    old["card"]["validation"] = "一次导出通过"
    draft = assignment["episodes"][0]["drafts"][0]
    draft["card"].update(
        status="failed_attempt",
        signal="test",
        validation=draft["quote"],
        validation_witnessed=witnessed,
    )
    hub = Hub(lambda _: pytest.fail("failure-only draft reached merge"))
    changes = prepare_merge(hub, plan)
    assert not hub.seen
    assert changes["draft_entries"][draft["draft_id"]]["entries"] == []
    assert changes["topics"][0]["topic"]["experiences"] == [old]


@pytest.mark.parametrize("status", ["candidate", "verified"])
def test_mixed_drafts_keep_the_correction_with_failure_context(status):
    plan = _experience_plan("分批导出通过" if status == "verified" else "建议分批导出")
    assignment = plan["assignments"][0]
    assignment["topic"]["experiences"] = []
    drafts = assignment["episodes"][0]["drafts"]
    draft = drafts[0]
    drafts.insert(0, {**draft, "draft_id": "failed", "card": {"status": "failed_attempt"}})
    draft["card"].update(
        status=status,
        apply_steps="1. 分批导出",
        failed_attempt="一次导出超时",
        signal="test" if status == "verified" else "none",
        validation=draft["quote"] if status == "verified" else None,
    )
    changes = prepare_merge(Hub(lambda _: pytest.fail("no existing cards")), plan)
    (saved,) = changes["topics"][0]["topic"]["experiences"]
    assert saved["exp_status"] == status
    assert changes["draft_entries"]["failed"]["entries"] == []
    assert saved["card"]["failed_attempt"] == "一次导出超时"
    assert (saved["signal"], saved["card"]["validation"]) == (
        ("test", draft["quote"]) if status == "verified" else ("none", None)
    )


def test_refute_replaces_only_the_disproved_step_with_a_verified_solution():
    plan = _experience_plan("100 万条订单一次导出时内存耗尽")
    assignment = plan["assignments"][0]
    old = assignment["topic"]["experiences"][0]
    old["exp_status"] = "verified"
    old["card"] = {
        "task": "导出订单",
        "problem": "内存耗尽",
        "apply_conditions": "100 万条订单",
        "apply_steps": "1. 检查订单数量\n2. 一次导出",
        "validation": "一次导出通过",
    }
    draft = assignment["episodes"][0]["drafts"][0]
    result = "一次导出内存耗尽，分批导出 100 万条通过"
    revised = {
        **old["card"],
        "why": None,
        "failed_attempt": draft["quote"],
        "apply_steps": "1. 检查订单数量\n2. 分批导出",
        "validation": result,
    }
    draft["card"] = {
        **revised,
        "status": "verified",
        "signal": "test",
        "validation_witnessed": True,
    }
    proposal = {**action(old["id"], "refute"), "card": revised}
    changes = prepare_merge(Hub(lambda ids: [proposal]), plan)
    (saved,) = changes["topics"][0]["topic"]["experiences"]
    assert saved["exp_status"] == "verified" and saved["signal"] == "test"
    assert saved["sources"][-1]["action"] == "refute"
    assert saved["card"] == {**revised, "anchors": []}
    assert saved["history"][-1]["card"]["validation"] == "一次导出通过"


@pytest.mark.parametrize(
    ("op", "status", "expected"),
    [
        ("update", "verified", "verified"),
        ("confirm", "verified", "verified"),
        ("update", "failed_attempt", "candidate"),
        ("confirm", "candidate", "candidate"),
    ],
)
def test_candidate_promotion_requires_success_and_copies_evidence(op, status, expected):
    plan = _experience_plan()
    a = plan["assignments"][0]
    draft = a["episodes"][0]["drafts"][0]
    draft["card"].update(
        status=status, signal="test", validation="pool check", validation_witnessed=True
    )
    proposal = action("card", op)
    if op == "update":
        proposal["card"] = {
            "task": "pool",
            "problem": "timeout",
            "apply_steps": "check",
            "apply_conditions": None,
            "failed_attempt": "failed" if status == "failed_attempt" else None,
            "why": None,
            "validation": None,
        }
    saved = prepare_merge(Hub(lambda _: [proposal]), plan)["topics"][0]["topic"]["experiences"][0]
    assert saved["exp_status"] == expected
    if expected == "verified":
        assert (saved["signal"], saved["card"]["validation"]) == ("test", "pool check")


def test_blocked_updates_do_not_create_opposition_or_duplicate_pending_cards():
    plan = plan_with("X", "Y")
    draft = plan["assignments"][0]["episodes"][0]["drafts"][0]
    draft["card"].update(
        status="verified", signal="test", validation="ok", validation_witnessed=True
    )
    long_steps = "\n".join(f"{i}. step" for i in range(1, 10))
    proposal = {
        "task": "pool",
        "problem": "timeout",
        "apply_steps": long_steps,
        "apply_conditions": None,
        "failed_attempt": None,
        "why": None,
        "validation": "ok",
    }
    changes = prepare_merge(
        Hub(lambda ids: [{**action(k, "update"), "card": proposal} for k in ids]), plan
    )
    x, y, added = changes["topics"][0]["topic"]["experiences"]
    assert x["sources"] == y["sources"] == []
    assert added["exp_status"] == "candidate"


@pytest.mark.parametrize("result", ["  ", "check run …[省略]… 12 passed"])
def test_s4_keeps_only_witnessed_nonblank_evidence_without_expanding_it(result):
    plan = _experience_plan()
    a = plan["assignments"][0]
    a["topic"]["experiences"] = []
    draft = a["episodes"][0]["drafts"][0]
    draft["card"].update(
        status="verified", signal="test", validation=result, validation_witnessed=True
    )
    (saved,) = prepare_merge(Hub(lambda _: []), plan)["topics"][0]["topic"]["experiences"]
    assert "validation_witnessed" not in saved["card"]
    if result.strip():
        assert (saved["exp_status"], saved["signal"], saved["card"]["validation"]) == (
            "verified",
            "test",
            result,
        )
    else:
        assert (saved["exp_status"], saved["signal"]) == ("candidate", "none")
        assert not saved["card"].get("validation")


def _entry_correction(quote):
    plan = _experience_plan(quote)
    assignment = plan["assignments"][0]
    draft = assignment["episodes"][0]["drafts"][0]
    draft["source_refs"][0]["end"] = len(quote)
    draft["card"] = {
        "task": "定位配置入口",
        "problem": "从哪里读取配置",
        "apply_steps": "1. 查看 loader.py",
        "apply_conditions": None,
        "failed_attempt": None,
        "why": None,
        "validation": None,
    }
    old = assignment["topic"]["experiences"][0]
    old["card"] = {**draft["card"], "apply_steps": "1. 查看 settings.py"}
    return plan, {**action(old["id"], "refute"), "card": draft["card"]}


def test_candidate_correction_uses_redacted_quote_only_for_matching_batches():
    from unittest.mock import Mock

    plan, correction = _entry_correction(
        "入口是 loader.py，之前的 settings.py 有误。 token=example"
    )
    old = plan["assignments"][0]["topic"]["experiences"]
    for i in range(11):
        status = "verified" if i % 2 else "failed_attempt"
        old.append({**old[0], "id": str(i), "exp_status": status})
    hub = Hub(lambda ids: [correction] if "card" in ids else [action(None, "add")])
    hub.write = Mock(wraps=hub.write)
    hub.judge = Mock(wraps=hub.judge)
    changes = prepare_merge(hub, plan)
    assert hub.write.call_count == 2
    for call in hub.write.call_args_list:
        payload = call.args[3]
        new = json.loads(payload["{{new_card}}"])
        batch = json.loads(payload["{{candidates}}"])
        if any(item["id"] == "card" for item in batch):
            assert new["quote"] == "入口是 loader.py，之前的 settings.py 有误。 [REDACTED:secret]"
        else:
            assert "quote" not in new
    for call in hub.judge.call_args_list:
        assert "quote" not in call.args[1]["new"]
    saved = changes["topics"][0]["topic"]["experiences"][0]
    assert saved["id"] == "card" and saved["version"] == 2
    assert saved["sources"][-1]["action"] == "refute"
    assert saved["history"][-1]["card"]["apply_steps"] == "1. 查看 settings.py"
    assert saved["card"]["apply_steps"] == "1. 查看 loader.py"
    assert "quote" not in saved["card"]
    assert saved["exp_status"] == "candidate" and saved["signal"] == "none"
    assert saved["card"]["validation"] is None and saved["card"]["failed_attempt"] is None


@pytest.mark.parametrize("status", ["verified", "failed_attempt"])
def test_quote_exception_is_per_target_in_mixed_batch(status):
    plan, correction = _entry_correction("旧入口有误，应查 loader.py。")
    old = plan["assignments"][0]["topic"]["experiences"]
    old.append({**old[0], "id": "protected", "exp_status": status})
    hub = Hub(lambda ids: [correction, {**correction, "target_id": "protected"}])
    changes = prepare_merge(hub, plan)
    updated, protected, separate = changes["topics"][0]["topic"]["experiences"]
    assert updated["version"] == 2
    assert protected["version"] == 1 and protected["card"] == old[1]["card"]
    assert separate["exp_status"] == "candidate"


@pytest.mark.parametrize("case", ["blank", "untraceable", "oversized"])
def test_candidate_correction_keeps_existing_protections(case):
    plan, correction = _entry_correction(" " if case == "blank" else "请改查 loader.py。")
    hub = Hub(lambda ids: [correction])
    if case == "untraceable":
        plan["assignments"][0]["episodes"][0]["drafts"][0]["source_refs"][0]["end"] = 0
    if case == "oversized":
        correction["card"]["apply_steps"] = "\n".join(f"{i}. check" for i in range(1, 10))
    result = prepare_merge(hub, plan)
    original, separate = result["topics"][0]["topic"]["experiences"]
    assert original["version"] == 1 and original["card"]["apply_steps"] == "1. 查看 settings.py"
    assert separate["exp_status"] == "candidate"


def test_project_fact_supplement_keeps_existing_entry_point():
    plan, reply = _entry_correction("settings.py 负责加载项目配置。")
    reply["action"] = "update"
    reply["card"]["apply_steps"] = "1. 查看 settings.py 中的项目配置加载逻辑"
    changes = prepare_merge(Hub(lambda ids: [reply]), plan)
    (updated,) = changes["topics"][0]["topic"]["experiences"]
    assert updated["sources"][-1]["action"] == "update"
    assert updated["card"]["apply_steps"] == reply["card"]["apply_steps"]
    assert updated["exp_status"] == "candidate"


def test_checkpointed_candidate_correction_tracks_the_quote():
    from unittest.mock import Mock

    from memos.project_memory.entry_checkpoint import checkpoints

    first = "入口是 loader.py，旧入口有误。"
    second = "入口是 loader.py，旧入口无误。"
    plan, correction = _entry_correction(first)
    hub = Hub(lambda ids: [correction])
    hub.write = Mock(wraps=hub.write)
    saved = {}
    with checkpoints({}, saved.update):
        prepare_merge(hub, deepcopy(plan))
    with checkpoints(saved, saved.update):
        prepare_merge(hub, deepcopy(plan))
        plan["assignments"][0]["episodes"][0]["drafts"][0]["quote"] = second
        prepare_merge(hub, plan)
    assert [
        json.loads(call.args[3]["{{new_card}}"]).get("quote") for call in hub.write.call_args_list
    ] == [first, second]
