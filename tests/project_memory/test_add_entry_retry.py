"""Storage conflicts stay in S4. Content repair runs in S4."""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from memos.project_dbs.item import AddStage, JsonPart
from memos.project_memory.add_queue.steps import entries as entries_module
from memos.project_memory.add_queue.steps.common import AddResult, StepContext
from memos.project_memory.add_queue.steps.entries import (
    MAX_ENTRY_RETRIES,
    EntryStep,
    _failed_drafts,
    _mark_committed,
)
from memos.project_memory.extract.repair import repair_draft


def _job(**extra):
    values = {
        "stage": AddStage.ORGANIZE_ENTRIES,
        "episode_id": "episode",
        "drafts": [],
        "topic_ids": [],
        "organize_result": JsonPart.model_validate({}),
        "lease_token": "lease",
    }
    values.update(extra)
    return SimpleNamespace(**values)


def _step(step_class, hub=None):
    store = Mock(dim=3)
    clock = lambda: datetime(2026, 12, 8, tzinfo=timezone.utc)  # noqa: E731
    ctx = StepContext(store, hub, embedding_model_id="m", clock=clock)
    return step_class(Mock(), ctx)


class RepairHub:
    def __init__(self, reply):
        self.reply = reply
        self.calls = []

    def write(self, scope, prompt, inputs, placeholders=None):
        self.calls.append((scope, inputs))
        if scope != "draft.repair":
            return {}
        return self.reply


def test_a_failed_entry_names_the_draft_behind_it():
    changeset = {
        "draft_entries": {
            "d1": {"kind": "decision", "entries": ["decision_a"]},
            "d2": {"kind": "experience", "entries": ["exp_b"]},
        }
    }
    failures = [{"entry_ids": ["decision_a"], "reason": "version_conflict"}]

    assert _failed_drafts(changeset, failures) == [
        {"draft_id": "d1", "kind": "decision", "reason": "version_conflict"}
    ]


def test_a_failure_without_a_known_draft_names_nothing():
    changeset = {"draft_entries": {"d1": {"kind": "timeline", "entries": ["t1"]}}}
    assert _failed_drafts(changeset, [{"entry_ids": ["t9"], "reason": "x"}]) == []


def test_marking_committed_keeps_only_the_failed_drafts_open():
    plan = {
        "assignments": [
            {
                "episodes": [
                    {
                        "drafts": [
                            {"draft_id": "d1"},
                            {"draft_id": "d2", "committed": True},
                        ]
                    }
                ]
            }
        ]
    }

    marked = _mark_committed(plan, {"d2"})

    assert [d["committed"] for d in marked["assignments"][0]["episodes"][0]["drafts"]] == [
        True,
        False,
    ]


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        (
            {"draft": {"content": "池大小设为 8", "quote": "把池调到 8"}},
            ("池大小设为 8", "把池调到 8"),
        ),
        ({"draft": {"content": "", "quote": "q"}}, ("池大小设为 16", "池大小设为 16")),
        ({"draft": None}, ("池大小设为 16", "池大小设为 16")),
        ({}, ("池大小设为 16", "池大小设为 16")),
    ],
)
def test_repair_replaces_only_the_fields_the_model_returns(reply, expected):
    draft = {
        "draft_id": "d1",
        "kind": "decision",
        "content": "池大小设为 16",
        "quote": "池大小设为 16",
        "source_refs": [{"message_id": "m", "start": 0, "end": 4}],
        "authors": ["alice"],
    }
    hub = RepairHub(reply)

    repaired = repair_draft(hub, draft, "version_conflict")

    assert (repaired["content"], repaired["quote"]) == expected
    assert (repaired["draft_id"], repaired["kind"], repaired["authors"]) == (
        "d1",
        "decision",
        ["alice"],
    )
    assert repaired["source_refs"] == draft["source_refs"]


def test_repair_keeps_the_identity_fields_the_model_tries_to_change():
    draft = {"draft_id": "d1", "kind": "decision", "content": "a", "quote": "a",
             "source_refs": [], "authors": ["alice"]}  # fmt: skip
    hub = RepairHub(
        {
            "draft": {
                "draft_id": "other",
                "kind": "experience",
                "content": "b",
                "quote": "b",
                "authors": ["bob"],
            }
        }  # fmt: skip
    )

    repaired = repair_draft(hub, draft, "quote_not_found")

    assert (repaired["draft_id"], repaired["kind"], repaired["authors"]) == (
        "d1",
        "decision",
        ["alice"],
    )


@pytest.mark.parametrize("reason", ["version_conflict", "quote_not_found"])
def test_entry_write_keeps_the_job_in_s4_with_the_failed_drafts(monkeypatch, reason):
    changeset = {
        "draft_entries": {"d1": {"kind": "decision", "entries": ["decision_a"]}},
        "topics": [],
    }
    monkeypatch.setattr(
        entries_module,
        "commit_changeset",
        lambda *_args, **_kwargs: {
            "topic_ids": ["topic"],
            "entries_failed": [{"entry_ids": ["decision_a"], "reason": reason}],
        },
    )
    plan = {"assignments": [{"episodes": [{"drafts": [{"draft_id": "d1"}, {"draft_id": "d2"}]}]}]}
    job = _job(organize_result=JsonPart.model_validate({"topic_plan": plan}))
    result = AddResult(target=AddStage.DONE, data={"changeset": changeset})
    cur = Mock()

    _step(EntryStep).write(cur, None, job, result)

    assert result.target == AddStage.ORGANIZE_ENTRIES
    sql, params = cur.execute.call_args.args
    assert "stage = %s" in sql and "organize_result - 'retry'" in sql
    assert params[0] == int(AddStage.ORGANIZE_ENTRIES)
    assert params[2:] == ("episode", int(AddStage.DONE))
    payload = params[1]
    # json_value binds the payload as JSONB (psycopg2 Json wraps the plain value).
    data = payload.adapted
    assert data["retry"]["round"] == 1
    assert data["retry"]["drafts"] == [{"draft_id": "d1", "kind": "decision", "reason": reason}]
    assert [
        d["committed"] for d in data["topic_plan"]["assignments"][0]["episodes"][0]["drafts"]
    ] == [
        False,
        True,
    ]


def test_entry_write_fails_explicitly_after_the_last_round(monkeypatch):
    changeset = {"draft_entries": {"d1": {"kind": "decision", "entries": ["decision_a"]}}}
    monkeypatch.setattr(
        entries_module,
        "commit_changeset",
        lambda *_args, **_kwargs: {
            "topic_ids": ["topic"],
            "entries_failed": [{"entry_ids": ["decision_a"], "reason": "version_conflict"}],
        },
    )
    job = _job(
        organize_result=JsonPart.model_validate(
            {"retry": {"round": MAX_ENTRY_RETRIES, "drafts": []}, "warnings": []}
        )
    )
    result = AddResult(target=AddStage.DONE, data={"changeset": changeset})
    cur = Mock()

    _step(EntryStep).write(cur, None, job, result)

    assert result.error["reason"] == "VERSION_CONFLICT_RETRY_EXHAUSTED"
    assert result.error["code"] is None and result.error["retry_exhausted"]
    assert result.error["attempt"] == MAX_ENTRY_RETRIES + 1
    assert "ENTRY_DROPPED" not in str(cur.execute.call_args)


def test_repair_mapping_keeps_decision_targets():
    plan = {"staging_episode": {"drafts": [{"draft_id": "d1"}]}}
    _mark_committed(plan, {"d1"}, {"d1": {"kind": "decision", "entries": ["a", "b"]}}, {"b"})
    draft = plan["staging_episode"]["drafts"][0]
    assert draft["retry_entry_ids"] == ["b"]
    assert draft["committed_entry_ids"] == ["a"]


def test_s4_repairs_the_failed_drafts_and_marks_the_rest_committed():
    plan = {
        "assignments": [
            {
                "episodes": [
                    {
                        "drafts": [
                            {"draft_id": "d1", "kind": "decision", "content": "旧", "quote": "旧"},
                            {
                                "draft_id": "d2",
                                "kind": "timeline",
                                "content": "已提交",
                                "quote": "已提交",
                            },
                        ]
                    }
                ]
            }
        ]
    }
    hub = RepairHub({"draft": {"draft_id": "d1", "content": "新", "quote": "旧"}})
    job = _job(
        drafts=[
            JsonPart.model_validate(
                {"draft_id": "d1", "kind": "decision", "content": "旧", "quote": "旧"}
            )
        ],
        organize_result=JsonPart.model_validate(
            {
                "topic_plan": plan,
                "retry": {
                    "round": 1,
                    "drafts": [{"draft_id": "d1", "kind": "decision", "reason": "quote_not_found"}],
                },
            }
        ),
    )

    result = _step(EntryStep, hub)._repair(job, job.organize_result.model_dump())

    assert result.target == AddStage.ORGANIZE_ENTRIES
    repaired = job.organize_result.model_dump(mode="json")
    drafts = repaired["topic_plan"]["assignments"][0]["episodes"][0]["drafts"]
    assert [(d["draft_id"], d["content"], d["committed"]) for d in drafts] == [
        ("d1", "新", False),
        ("d2", "已提交", True),
    ]
    assert repaired["retry"]["status"] == "repaired"
    assert job.drafts[0].model_dump(mode="json")["content"] == "新"


@pytest.mark.parametrize("reused", [False, True])
def test_timeline_repair_checks_the_original_request_in_one_call(reused):
    draft = {
        "kind": "timeline",
        "draft_id": "d",
        "content": "Chart created.",
        "quote": "The latency chart was created.",
        "source_refs": [{"message_id": "answer"}],
    }
    if reused:
        draft["message_seq"] = 2
    episode = {"id": "episode", "drafts": [draft], "user_language_sample": "Now publish it."}
    data = {
        "topic_plan": {"staging_episode": episode},
        "retry": {"round": 1, "drafts": [{"draft_id": "d", "reason": "unsupported"}]},
    }
    hub = RepairHub({"draft": {"content": draft["quote"], "verified_change": True}})
    hub.judge = Mock()
    step = _step(EntryStep, hub)
    request = "Draw a latency chart."
    step.store.load_episode.return_value = {
        "messages": [
            {"role": "user", "turn_id": "1", "message_id": "ask", "content": request},
            {
                "role": "assistant",
                "turn_id": "1",
                "message_id": "answer",
                "message_seq": 2,
                "content": draft["quote"],
            },
            {"role": "user", "turn_id": "2", "message_id": "next", "content": "Now publish it."},
        ]
    }
    if reused:
        step.store.load_episode.return_value["messages"].append(
            {
                "role": "assistant",
                "turn_id": "2",
                "message_id": "answer",
                "message_seq": 4,
                "content": "Published.",
            }
        )
    job = _job(organize_result=JsonPart.model_validate(data))
    step._repair(job, job.organize_result.model_dump())
    assert [scope for scope, _ in hub.calls] == ["draft.repair"]
    assert hub.calls[0][1]["user_language_sample"] == request
    hub.judge.assert_not_called()
    plan = job.organize_result.model_dump()["topic_plan"]
    assert plan["staging_episode"]["drafts"][0]["content"] == draft["quote"]


def test_experience_repair_only_accepts_extracted_card_fields():
    card = {"task": "导出", "problem": "超时", "apply_steps": "1. 分批导出"}
    draft = {"kind": "experience", "content": "分批导出", "quote": "分批导出", "card": card}
    fixed = {**card, "why": "单批处理时间过长"}
    hub = RepairHub({"draft": {"reason_quote": "超时", "card": {**fixed, "anchors": ["x.py"]}}})
    repaired = repair_draft(hub, draft, "repair")
    assert "reason_quote" not in repaired
    assert repaired["card"] == fixed


def test_same_decision_draft_on_two_topics_retries_one_operation():
    from copy import deepcopy

    from tests.project_memory.helpers import plan_new_entries
    from tests.project_memory.test_add_merge import plan_for

    plan = plan_for({"kind": "decision", "content": "Use eight slots"})
    second = deepcopy(plan["assignments"][0])
    second["topic"]["id"] = "second"
    plan["assignments"].append(second)
    plan["entry_routes"] = {"draft": ["topic", "second"]}
    change = plan_new_entries(plan)
    written = change["draft_entries"]
    (key,) = written["draft"]["entries"]
    assert set(change["decision_batch"]["rows"][key]["topic_ids"]) == {"topic", "second"}
    _mark_committed(plan, {"draft"}, written, {key})
    for assignment in plan["assignments"]:
        draft = assignment["episodes"][0]["drafts"][0]
        assert draft["retry_entry_ids"] == [key] and not draft["committed"]
    assert plan_new_entries(plan)["draft_entries"] == written


def test_pre_routing_retry_only_targets_the_pending_topic():
    from copy import deepcopy

    from memos.project_dbs.postgres_writer import stable_entry_id
    from tests.project_memory.helpers import plan_new_entries
    from tests.project_memory.test_add_merge import plan_for

    plan = plan_for({"kind": "decision", "content": "Use eight slots"})
    first = plan["assignments"][0]
    second = deepcopy(first)
    second["topic"]["id"] = "second"
    plan["assignments"].append(second)
    # This job started before entry_routes existed. S4 already wrote the first copy.
    first["episodes"][0]["drafts"][0]["committed"] = True
    second["episodes"][0]["drafts"][0].update(
        committed=False, committed_entry_ids=[stable_entry_id("decision", "topic:draft")]
    )
    change = plan_new_entries(plan)
    written = change["draft_entries"]
    (key,) = written["draft"]["entries"]
    assert change["decision_batch"]["rows"][key]["topic_ids"] == ["second"]


def test_unknown_write_failure_cannot_end_successfully(monkeypatch):
    monkeypatch.setattr(
        entries_module,
        "commit_changeset",
        lambda *a, **kw: {"topic_ids": [], "entries_failed": [{"entry_ids": ["missing"]}]},
    )
    result = AddResult(target=AddStage.DONE, data={"changeset": {}})
    _step(EntryStep).write(Mock(), None, _job(), result)
    assert result.error["reason"] == "PREPARE_FAILED"


def test_repair_of_unbound_episode_discards_stale_assignment_for_s3():
    draft = {"draft_id": "d", "kind": "decision", "content": "before", "quote": "before"}
    job = _job(
        stage=AddStage.ORGANIZE_ENTRIES,
        space_id="s",
        drafts=[JsonPart.model_validate(draft)],
        organize_result=JsonPart.model_validate(
            {
                "topic_plan": {
                    "attachment": {"owner": "episode"},
                    "assignments": [
                        {
                            "topic": {"id": "gone"},
                            "episodes": [{"id": "episode", "drafts": [draft]}],
                        }
                    ],
                },
                "retry": {"round": 1, "drafts": [{"draft_id": "d", "reason": "quote_not_found"}]},
            }
        ),
    )
    step = _step(EntryStep, RepairHub({"draft": {"content": "new"}}))
    step.store.load_episode.return_value = {"id": "episode", "space_id": "s", "topic_ids": []}
    result = step._repair(job, job.organize_result.model_dump())
    assert result.target == AddStage.ORGANIZE_TOPICS
    assert "topic_plan" not in job.organize_result.model_dump()
    assert job.drafts[0].content == "new"


def test_repair_missing_source_is_not_silently_completed():
    job = _job(
        stage=AddStage.ORGANIZE_ENTRIES,
        organize_result=JsonPart.model_validate(
            {"topic_plan": {"assignments": []}, "retry": {"drafts": [{"draft_id": "missing"}]}}
        ),
    )
    result = _step(EntryStep)._repair(job, job.organize_result.model_dump())
    assert result.error["reason"] == "PREPARE_FAILED"


@pytest.mark.parametrize(
    "field",
    [None, "problem", "apply_conditions", "apply_steps", "validation", "signal", "status", "quote"],
)
def test_experience_repair_only_retains_unchanged_verified_evidence(field):
    card = {
        "task": "export",
        "problem": "timeout",
        "apply_steps": "batch",
        "apply_conditions": "large files",
        "validation": "passed",
        "signal": "test",
        "status": "verified",
        "validation_witnessed": True,
    }
    draft = {
        "kind": "experience",
        "quote": "split export into batches",
        "content": "batch export",
        "card": card,
    }
    fixed = {"card": dict(card)}
    if field == "quote":
        fixed["quote"] = "changed"
    elif field:
        fixed["card"][field] = "changed"
    hub = RepairHub({"draft": fixed})
    result = repair_draft(hub, draft, "repair")
    assert result["card"]["validation_witnessed"] is (field is None)
    assert len(hub.calls) == 1


def test_exhausted_draft_cannot_consume_another_drafts_guarantee(monkeypatch):
    from memos.project_memory.config import S4Settings
    from memos.project_memory.entry_quota import RetryQuota

    monkeypatch.setattr(entries_module, "quota", RetryQuota(S4Settings(retry_ratio=0)))
    drafts = [{"draft_id": k, "kind": "experience"} for k in ("old", "fresh")]
    prior = {
        "topic_plan": {"staging_episode": {"drafts": drafts}},
        "retry": {
            "draft_counts": {"old": 4, "fresh": 1},
            "reason": "VERSION_CONFLICT",
            "entries": {"old": ["old"], "fresh": ["fresh"]},
        },
        "entries_failed": [
            {"entry_type": "experience", "entry_ids": [k], "reason": "version_conflict"}
            for k in ("old", "fresh")
        ],
    }
    job = _job(lease_token=None, organize_result=JsonPart.model_validate(prior))
    step = _step(EntryStep)
    step.store.load_episode.return_value = prior

    def prepare(ctx, plan, finish, job):
        assert [d["draft_id"] for d in drafts if not d.get("committed")] == ["fresh"]
        return {"draft_entries": {"fresh": {"kind": "experience", "entries": ["fresh"]}}}

    monkeypatch.setattr(entries_module, "prepare_entries", prepare)
    result = step.work(job)
    assert not result.error
    changes = result.data["changeset"]
    assert changes["deferred_failures"] == [
        dict(prior["entries_failed"][0], deferred=True, deferred_drafts=["old"])
    ]
    assert changes["draft_entries"]["old"]["entries"] == ["old"]
