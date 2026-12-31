"""Detached Formation keeps the same operation gates as a worker-owned S4."""

from unittest.mock import Mock

import pytest

from memos.project_dbs import sql
from memos.project_dbs.postgres_writer import stable_entry_id
from memos.project_memory import add_runtime
from memos.project_memory.add_store import json_value
from memos.project_memory.formation_run import FormationRun
from tests.project_memory import test_add_runtime as queue
from tests.project_memory.helpers import task_status


store, add_store = queue.store, queue.add_store


@pytest.fixture
def pending(store, project_db, monkeypatch):
    runtime = queue._settled_runtime(store, project_db, queue._staging_hub())
    with monkeypatch.context() as m:
        m.setattr(runtime, "_complete_formation", lambda plan, **kw: {"ran": False})
        runtime.flush("test")
    (plan,) = add_runtime.pending_formation_plans(store, "test")
    return runtime, plan


@pytest.mark.parametrize(
    ("deferred", "reason"), [(False, "VERSION_CONFLICT"), (True, "HOT_QUEUE_WAIT")]
)
def test_formation_conflict_reclaims_do_not_spend_model_budget_or_split(
    store, pending, monkeypatch, deferred, reason
):
    runtime, plan = pending
    monkeypatch.setattr(add_runtime, "prepare_entries", Mock(return_value={}))
    monkeypatch.setattr(
        add_runtime,
        "commit_formation",
        Mock(
            return_value={
                "remaining_plan": plan,
                "entries_failed": [{"reason": "version_conflict", "deferred": deferred}],
            }
        ),
    )
    log = Mock()
    monkeypatch.setattr(add_runtime, "logger", log)
    for _ in range(12):
        outcome = runtime._complete_formation(plan)
        assert outcome["reason"] == reason and not outcome["exhausted"]
        data = store.load_episode(plan["attachment"]["owner"])["organize_result"]
        assert data["formation_run"]["failures"] == 0
        assert len(data["formation_plan"]["assignments"][0]["episodes"]) == 2
    log.warning.assert_not_called()


def test_upgrade_old_conflict_counter_cannot_preempt_the_new_clock(store, pending):
    _, plan = pending
    owner = plan["attachment"]["owner"]
    with store.transaction() as cur:
        cur.execute(
            sql.MERGE_ORGANIZE_RESULT,
            (
                json_value(
                    {
                        "formation_run": {
                            "key": plan["attachment"]["key"],
                            "failures": 3,
                            "reason": "VERSION_CONFLICT",
                            "records": {"resume": True},
                        }
                    }
                ),
                owner,
            ),
        )
    run = FormationRun(store, plan)
    assert run.claim(False)[1] is None
    assert run.state["failures"] == 0 and run.state["records"]["resume"]
    run.release("MODEL_CALL_FAILED")
    new = FormationRun(store, plan)
    assert new.claim(False)[1] is None
    new.release("VERSION_CONFLICT")
    resumed = FormationRun(store, plan)
    assert resumed.claim(False)[1] is None
    assert resumed.state["failures"] == 1


@pytest.mark.parametrize("failed_owner", [False, True])
def test_formation_timeout_only_fails_affected_member_and_keeps_topic_receipts(
    store, project_db, pending, failed_owner
):
    runtime, plan = pending
    owner = plan["attachment"]["owner"]
    with store.transaction() as cur:
        cur.execute("SELECT episode_id, task_ids FROM add_jobs")
        tasks = {row["episode_id"]: row["task_ids"][0] for row in cur.fetchall()}
        other = next(eid for eid in tasks if eid != owner)
        failed, ok = (owner, other) if failed_owner else (other, owner)
        plan["s4_committed"] = {
            "confirm": {"episode_id": failed, "entries": ["own_finished"]},
            "independent": {"episode_id": ok, "entries": ["other_finished"]},
        }
        plan["s4_conflicts"] = {
            "lost": {
                "episode_id": failed,
                "ops": {
                    "retry_a": {
                        "entry_id": "a",
                        "state": "timed_out",
                        "first_conflict_at": 0,
                        "retries": 3,
                    }
                },
            },
            "saved": {
                "episode_id": ok,
                "ops": {
                    "retry_b": {
                        "entry_id": "b",
                        "state": "committed",
                        "retries": 0,
                    }
                },
            },
        }
        cur.execute(sql.MERGE_ORGANIZE_RESULT, (json_value({"formation_plan": plan}), owner))
    result = runtime._complete_formation(plan)
    assert result["reason"] == "VERSION_CONFLICT_RETRY_EXHAUSTED" and result["exhausted"]
    assert result["topic_ids"] and not add_runtime.pending_formation_plans(store, "test")
    for eid in tasks:
        state = task_status(store, project_db, tasks[eid])
        assert state["status"] == ("failed" if eid == failed else "completed")
        assert state["memory_views"]["project"]["memory_ids"] == result["topic_ids"]
        episode = store.load_episode(eid)
        assert episode["stage"] == 5 and not episode.get("error")
        error = episode["organize_result"].get("formation_error")
        if eid == failed:
            assert error["reason"] == result["reason"] and error["attempt"] == 4
            assert "retry_b" not in str(error)
            assert error["partial_result"]["commit_state"] == "partial"
            committed = error["partial_result"]["commit_receipt"]["committed"]
            assert committed["confirm"] == ["own_finished"]
            assert "independent" not in committed and "saved" not in committed
        else:
            assert not error


def test_real_partial_receipt_survives_reclaim_then_recovers(store, pending, monkeypatch):
    from memos.project_memory import entry_publish

    runtime, plan = pending
    original = entry_publish._write_topics
    attempted = []

    def conflict(cursor, changes, *args):
        decisions = {
            did: item
            for did, item in changes["draft_entries"].items()
            if item["kind"] == "decision"
        }
        if not decisions:
            return original(cursor, changes, *args)
        attempted.append(set(decisions))
        failures = []
        for did, item in decisions.items():
            (key,) = item["entries"]
            item["modifications"] = {key: did}
            failures.append(
                {
                    "entry_ids": [key],
                    "draft_ids": [did],
                    "entry_type": "decision",
                    "write_type": "modify",
                    "roots": [key],
                    "reason": "version_conflict",
                    "expected_version": 1,
                    "actual_version": 2,
                }
            )
        return {}, [], failures

    with monkeypatch.context() as m:
        m.setattr(entry_publish, "_write_topics", conflict)
        for i in range(5):
            result = runtime._complete_formation(plan)
            assert result["reason"] == "VERSION_CONFLICT" and not result["exhausted"]
            (plan,) = add_runtime.pending_formation_plans(store, "test")
            ops = plan["s4_conflicts"]
            assert len(ops) == 2
            assert all(d["ops"][did]["retries"] == i for did, d in ops.items())
            assert sum(d.get("warned", False) for d in ops.values()) == (2 if i == 4 else 0)
    assert len(attempted) == 5 and all(ids == attempted[0] for ids in attempted)
    result = runtime._complete_formation(plan)
    assert result["ran"] and len(result["moved"]) == 2
    assert not add_runtime.pending_formation_plans(store, "test")


def test_formation_isolation_only_carries_each_members_successes(store, pending):
    _, plan = pending
    owner = plan["attachment"]["owner"]
    members = {ep["id"] for a in plan["assignments"] for ep in a["episodes"]}
    plan["s4_committed"] = {
        f"saved-{member}": {"episode_id": member, "entries": [f"item-{member}"]}
        for member in members
    }
    with store.transaction() as cur:
        cur.execute(
            sql.MERGE_ORGANIZE_RESULT,
            (
                json_value(
                    {
                        "formation_plan": plan,
                        "formation_run": {
                            "key": plan["attachment"]["key"],
                            "failures": 2,
                            "reason": "MODEL_CALL_FAILED",
                            "records": {},
                        },
                    }
                ),
                owner,
            ),
        )
    run = FormationRun(store, plan)
    assert run.claim(False)[1] == "FORMATION_SPLIT"
    assert len(run.split) == len(members) == 2
    for part in run.split:
        member = part["attachment"]["owner"]
        assert part["s4_committed"] == {
            f"saved-{member}": {"episode_id": member, "entries": [f"item-{member}"]}
        }


@pytest.mark.parametrize("expired", [False, True])
def test_formation_snapshot_rollbacks_have_a_separate_budget(store, pending, monkeypatch, expired):
    from memos.project_memory.add_merge import StaleSnapshot

    runtime, plan = pending
    owner = plan["attachment"]["owner"]
    if expired:
        plan["s4_started_at"] -= 901
        with store.transaction() as cur:
            cur.execute(sql.MERGE_ORGANIZE_RESULT, (json_value({"formation_plan": plan}), owner))
    monkeypatch.setattr(add_runtime, "prepare_entries", Mock(side_effect=StaleSnapshot("moved")))
    for n in range(4):
        result = runtime._complete_formation(plan)
        assert result["reason"] == "SNAPSHOT_CHANGED"
        last = expired and n == 3
        assert result["exhausted"] == last
        state = store.load_episode(owner)["organize_result"]["formation_run"]
        assert state["failures"] == (3 if last else 0)
        assert state["snapshot_attempts"] == n + 1


def test_formation_skips_unpublished_draft_on_invalid_decision_plan(store, pending):
    runtime, plan = pending
    owner = plan["attachment"]["owner"]
    members = {ep["id"]: ep for a in plan["assignments"] for ep in a["episodes"]}
    other = next(eid for eid in members if eid != owner)
    # Simulate an older staged draft that has no corresponding stored Decision.
    draft = members[other]["drafts"][0]
    draft.update(draft_id="unpublished", committed=False)
    with store.transaction() as cur:
        # A real staged draft must also be present in the durable Episode.
        cur.execute(
            "UPDATE add_jobs SET drafts=jsonb_set(drafts,'{0,draft_id}',to_jsonb('unpublished'::text)) WHERE episode_id=%s",
            (other,),
        )
        cur.execute(sql.MERGE_ORGANIZE_RESULT, (json_value({"formation_plan": plan}), owner))
    original = runtime.context.hub.write.side_effect

    def invalid(scope, prompt, inputs):
        if scope == "dec.status":
            return {"actions": []}
        return original(scope, prompt, inputs)

    runtime.context.hub.write.side_effect = invalid
    result = runtime._complete_formation(plan)
    assert result["ran"] and result["topic_ids"]
    assert not add_runtime.pending_formation_plans(store, "test")
    for eid in members:
        ep = store.load_episode(eid)
        assert ep["topic_ids"] == result["topic_ids"]
        assert not ep["organize_result"].get("formation_error")
        assert ep["result"].get("failed_decisions", {}) == (
            {"unpublished": "DECISION_VALIDATION_FAILED"} if eid == other else {}
        )
    with store.transaction(readonly=True) as cur:
        cur.execute(
            "SELECT count(*) AS n FROM project_entries WHERE entry_type='decision' AND id=%s",
            (stable_entry_id("decision", f"status:test:{other}:unpublished"),),
        )
        assert cur.fetchone()["n"] == 0
