"""The persisted plan, never the process or whole draft, owns the conflict clock."""

import json

from unittest.mock import patch

import pytest

from memos.project_memory.config import S4Settings
from memos.project_memory.entry_conflicts import observe, timed_out


def event(plan, now, *, writes=None, failures=None, policy=None):
    changes = {"draft_entries": writes or edit("a", "A")}
    if failures is None:
        failures = [conflict("A")]
    return observe(plan, changes, failures, now, settings=policy)


def edit(did, *keys):
    return {
        did: {
            "kind": "decision",
            "entries": list(keys),
            "modifications": dict(zip(keys, keys, strict=True)),
        }
    }


def conflict(key, **extra):
    return {"entry_ids": [key], "reason": "version_conflict", "roots": [key], **extra}


@pytest.mark.parametrize("elapsed", [7199, 7200, 7201])
@pytest.mark.parametrize("retries", [0, 2, 3, 4])
def test_both_limits_are_required(elapsed, retries):
    plan = {}
    event(plan, 100)
    for n in range(retries):
        # Every claim can run on a different Worker.
        plan = json.loads(json.dumps(plan))
        event(plan, 100 + elapsed if n == retries - 1 else 101 + n)
    assert bool(timed_out(plan)) == (elapsed >= 7200 and retries >= 3)
    assert plan["s4_conflicts"]["a"]["ops"]["A"]["retries"] == retries


def test_third_retry_succeeds_after_two_hours():
    plan = {}
    for t in [0, 1, 2]:
        event(plan, t)
    event(plan, 8100, failures=[])
    assert not timed_out(plan)
    assert plan["s4_conflicts"]["a"]["ops"]["A"]["state"] == "committed"


def test_defer_and_external_failures_do_not_spend_retries():
    plan = {}
    for now in [0, 1, 2, 3]:
        event(plan, now, failures=[conflict("A", deferred=True)])
    event(plan, 100)
    for reason in ["model_call_failed", "entry_not_in_topic", "prepare_failed"]:
        event(plan, 200, failures=[conflict("A", reason=reason)])
    event(plan, 7300, failures=[conflict("A", deferred=True)])
    assert plan["s4_conflicts"]["a"]["ops"]["A"]["first_conflict_at"] == 100
    assert not timed_out(plan)
    event(plan, 7400)
    assert plan["s4_conflicts"]["a"]["ops"]["A"]["retries"] == 1


def test_slot_survives_retargeting_and_late_sibling_has_its_own_clock():
    plan = {}
    writes = {**edit("a", "A"), **edit("b", "A")}
    event(
        plan,
        0,
        writes=writes,
        failures=[conflict("A", draft_ids=["a"]), conflict("A", draft_ids=["b"], deferred=True)],
    )
    writes["a"].update(entries=["B"], modifications={"B": "A"})
    for now in [7000, 7100, 7200]:
        event(plan, now, writes=writes, failures=[conflict("B"), conflict("A")])
    assert len(timed_out(plan)) == 1
    assert timed_out(plan)[0]["entry_id"] == "B"
    assert plan["s4_conflicts"]["b"]["ops"]["A"]["first_conflict_at"] == 7000
    assert len(plan["s4_conflicts"]["a"]["ops"]) == 1


def test_one_task_denominator_counts_independent_edits_and_ignores_other_actions():
    plan = {}
    writes = {
        **edit("a", "A", "B"),
        **edit("b", "A"),
        "c": {"entries": ["C", "D"], "kind": "decision", "modifications": {}},
    }
    event(plan, 0, writes=writes, failures=[conflict("A"), conflict("B")])
    for now in range(1, 4):
        assert not any(
            e["warn"]
            for e in event(plan, now, writes=writes, failures=[conflict("A"), conflict("B")])
        )
    events = event(plan, 4, writes=edit("a", "A"))
    assert events[0]["warn"] and events[0]["quota"] == 9 and events[0]["task_retries"] == 10
    plan = json.loads(json.dumps(plan))
    assert not event(plan, 5)[0]["warn"]
    assert event(plan, 5, writes=edit("b", "A"))[0]["warn"]
    assert not event({}, 6)[0]["warn"]


def test_draft_threshold_and_quota_only_warn_once_together():
    policy = S4Settings(warn_retry_ratio=11)
    plan = {}
    for i in range(11):
        assert not event(plan, i, policy=policy)[0]["warn"]
    assert event(plan, 11, policy=policy)[0]["warn"]
    assert not event(plan, 12, policy=policy)[0]["warn"]
    assert not timed_out(plan)


def test_quota_warning_on_successful_retry():
    plan = {}
    for i in range(4):
        assert not event(plan, i)[0]["warn"]
    assert event(plan, 4, failures=[])[0]["warn"]


def test_effective_configuration_and_validation(monkeypatch):
    prefix = "PROJECT_MEMORY_ADD_S4_"
    for name, value in {
        "CONFLICT_TIMEOUT_SECONDS": "20",
        "MIN_CONFLICT_RETRIES": "1",
        "WARN_RETRIES": "8",
        "WARN_RETRY_RATIO": "4.1",
    }.items():
        monkeypatch.setenv(prefix + name, value)
    config = S4Settings.from_env()
    assert config == S4Settings(
        conflict_timeout_seconds=20, min_conflict_retries=1, warn_retries=8, warn_retry_ratio=4.1
    )
    for name, value in [
        ("CONFLICT_TIMEOUT_SECONDS", "0"),
        ("MIN_CONFLICT_RETRIES", "-1"),
        ("WARN_RETRY_RATIO", "nan"),
        ("WARN_RETRIES", "1.5"),
    ]:
        with patch.dict("os.environ", {prefix + name: value}), pytest.raises(ValueError):
            S4Settings.from_env()


@pytest.mark.parametrize(
    ("kind", "write_type"),
    [
        ("decision", "overwrite"),
        ("decision", "join"),
        ("decision", "create"),
        ("experience", "create"),
        ("experience", "join"),
        ("experience", "append"),
    ],
)
def test_legacy_non_modify_receipt_never_opens_a_conflict_clock(kind, write_type):
    plan = {}
    writes = {"d": {"kind": kind, "entries": ["a"]}}
    errors = [conflict("a", entry_type=kind, write_type=write_type)]
    assert event(plan, 0, writes=writes, failures=errors) == []
    assert not plan.get("s4_conflicts")


def test_diagnostics_separate_a_wait_from_an_actual_conflict_without_copying_payload():
    writes = {**edit("a", "A"), **edit("b", "A")}
    failures = [
        conflict("A", draft_ids=["a"], deferred=True, decision_edit={"secret": "omit"}),
        conflict("A", draft_ids=["b"], expected_version=2, actual_version=4, target_mode="fixed"),
    ]
    events = event({}, 0, writes=writes, failures=failures)
    assert "secret" not in str(events)
    assert [(e["draft_id"], e["reason"]) for e in events] == [
        ("a", "HOT_QUEUE_WAIT"),
        ("b", "VERSION_CONFLICT"),
    ]
    assert events[1]["target_mode"] == "fixed"
    assert events[1]["expected_version"] == 2 and events[1]["actual_version"] == 4


def test_one_logical_operation_can_have_two_receipt_keys_but_only_one_attempt():
    plan = {}
    writes = edit("d", "A", "B")
    writes["d"]["modifications"] = {"A": "same", "B": "same"}
    for i in range(3):
        events = event(plan, i, writes=writes, failures=[conflict("B")])
        assert len(events) == 1
        assert events[0]["state"] == "conflict" and events[0]["retries"] == i
        assert events[0]["entry_id"] == "B"


def test_nonmodify_receipt_is_scoped_to_its_draft_and_ignores_pending_writes():
    plan = {}
    writes = {
        "ok": {"kind": "experience", "entries": ["shared"], "episode_id": "ep"},
        "wait": {"kind": "experience", "entries": ["shared"], "modifications": {}},
        "model": {"kind": "decision", "entries": ["placeholder"], "unresolved": True},
        "failure": {"kind": "timeline", "entries": ["pending"]},
    }
    errors = [
        conflict("shared", draft_ids=["wait"], deferred=True),
        conflict("pending", reason="entry_failed"),
    ]
    event(plan, 0, writes=writes, failures=errors)
    assert plan["s4_committed"] == {"ok": {"episode_id": "ep", "entries": ["shared"]}}


@pytest.mark.parametrize("staging", [True, False])
def test_retry_diagnostics_link_task_and_physical_targets_without_text(staging):
    ep = {
        "id": "ep",
        "drafts": [{"draft_id": "a", "origin_task_id": "task", "content": "private draft"}],
    }
    plan = {"staging_episode": ep} if staging else {"assignments": [{"episodes": [ep]}]}
    failures = [
        conflict(
            "A",
            source_id="old",
            roots=["live"],
            expected_version=1,
            actual_version=2,
            target_mode="latest",
            decision_edit={"before": "private source"},
        )
    ]
    first = event(plan, 0, failures=failures)[0]
    wait = event(plan, 1, failures=[{**failures[0], "deferred": True}])[0]
    success = event(json.loads(json.dumps(plan)), 2, failures=[])[0]
    for record in (first, wait, success):
        assert record["task_id"] == "task" and record["episode_id"] == "ep"
        assert record["original_target"] == "old" and record["roots"] == ["live"]
        assert record["target_mode"] == "latest"
        assert "private" not in str(record)
    assert wait["expected_version"] == 1 and wait["actual_version"] == 2
    assert success["reason"] == "RETRY_SUCCEEDED" and success["retries"] == 1


@pytest.mark.parametrize("last", [7299, 7300])
def test_s4_time_includes_queue_wait_but_only_attempted_retries_count(last):
    plan = {"s4_started_at": 100}
    for t in [200, 5000, 7000, 7100]:
        event(plan, t, failures=[conflict("A", deferred=True)])
    for t in [7200, 7250, 7270]:
        event(plan, t)
        assert not timed_out(plan)
    (final,) = event(plan, last)
    assert final["retries"] == 3
    assert final["first_conflict_at"] == 7200
    assert final["s4_elapsed_ms"] == (last - 100) * 1000
    assert bool(timed_out(plan)) == (last >= 7300)


def test_old_s4_draft_still_gets_three_retries_per_operation():
    plan = {"s4_started_at": 0}
    for t in [9000, 9001, 9002]:
        event(plan, t)
        assert not timed_out(plan)
    event(plan, 9003, failures=[])
    assert not timed_out(plan)


def test_legacy_plan_recovers_first_s4_entry_not_later_claim_or_chat_time():
    from memos.project_memory.entry_conflicts import start_s4

    events = [
        {"stage": "extract", "event": "claimed", "at": "2020-01-01T00:00:00Z"},
        {
            "stage": "organize_topics",
            "event": "stage_done",
            "detail": {"next_stage": "organize_entries"},
            "at": "2022-01-01T00:00:00Z",
        },
        {"stage": "organize_entries", "event": "claimed", "at": "2022-01-01T01:00:00Z"},
    ]
    plan = {}
    assert start_s4(plan, 1800000000, events) == 1640995200
    assert start_s4(plan, 1900000000) == 1640995200
    assert start_s4({}, 1800000000, events[-1:]) == 1640998800
