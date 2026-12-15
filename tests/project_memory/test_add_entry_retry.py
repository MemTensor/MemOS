"""Entry-level retry: a failed entry sends its draft back to S2, shared count, then dropped."""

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
from memos.project_memory.add_queue.steps.extract import ExtractStep
from memos.project_memory.extract.repair import repair_draft


def _job(**extra):
    values = {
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
            "d1": {"kind": "decision", "entries": ["decision_a", "timeline_a"]},
            "d2": {"kind": "experience", "entries": ["exp_b"]},
        }
    }
    failures = [{"entry_ids": ["timeline_a"], "reason": "version_conflict"}]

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


def test_entry_write_moves_the_job_back_to_s2_with_the_failed_drafts(monkeypatch):
    changeset = {
        "draft_entries": {"d1": {"kind": "decision", "entries": ["decision_a"]}},
        "topics": [],
    }
    monkeypatch.setattr(
        entries_module,
        "commit_changeset",
        lambda *_args, **_kwargs: {
            "topic_ids": ["topic"],
            "entries_failed": [{"entry_ids": ["decision_a"], "reason": "version_conflict"}],
        },
    )
    plan = {"assignments": [{"episodes": [{"drafts": [{"draft_id": "d1"}, {"draft_id": "d2"}]}]}]}
    job = _job(organize_result=JsonPart.model_validate({"topic_plan": plan}))
    result = AddResult(target=AddStage.DONE, data={"changeset": changeset})
    cur = Mock()

    _step(EntryStep).write(cur, None, job, result)

    assert result.target == AddStage.EXTRACT
    sql, params = cur.execute.call_args.args
    assert "stage = %s" in sql and "organize_result - 'retry'" in sql
    assert params[0] == int(AddStage.EXTRACT)
    assert params[2:] == ("episode", int(AddStage.DONE))
    payload = params[1]
    # json_value binds the payload as JSONB (psycopg2 Json wraps the plain value).
    data = payload.adapted
    assert data["retry"]["round"] == 1
    assert data["retry"]["drafts"] == [
        {"draft_id": "d1", "kind": "decision", "reason": "version_conflict"}
    ]
    assert [
        d["committed"] for d in data["topic_plan"]["assignments"][0]["episodes"][0]["drafts"]
    ] == [
        False,
        True,
    ]


def test_entry_write_drops_the_entries_after_the_last_round(monkeypatch):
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

    assert result.target == AddStage.DONE
    sql, params = cur.execute.call_args.args
    assert "organize_result - 'retry'" in sql
    assert params[0].adapted["warnings"] == ["ENTRY_DROPPED:decision:version_conflict"]


def test_extract_repairs_the_failed_drafts_and_marks_the_rest_committed():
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
                    "drafts": [
                        {"draft_id": "d1", "kind": "decision", "reason": "version_conflict"}
                    ],
                },
            }
        ),
    )

    result = _step(ExtractStep, hub).work(job)

    assert result.target == AddStage.ORGANIZE_TOPICS
    repaired = job.organize_result.model_dump(mode="json")
    drafts = repaired["topic_plan"]["assignments"][0]["episodes"][0]["drafts"]
    assert [(d["draft_id"], d["content"], d["committed"]) for d in drafts] == [
        ("d1", "新", False),
        ("d2", "已提交", True),
    ]
    assert repaired["retry"]["status"] == "repaired"
    assert job.drafts[0].model_dump(mode="json")["content"] == "新"


def test_experience_repair_only_accepts_extracted_card_fields():
    card = {"task": "导出", "problem": "超时", "apply_steps": "1. 分批导出"}
    draft = {"kind": "experience", "content": "分批导出", "quote": "分批导出", "card": card}
    fixed = {**card, "why": "单批处理时间过长"}
    hub = RepairHub({"draft": {"reason_quote": "超时", "card": {**fixed, "anchors": ["x.py"]}}})
    repaired = repair_draft(hub, draft, "repair")
    assert "reason_quote" not in repaired
    assert repaired["card"] == fixed
