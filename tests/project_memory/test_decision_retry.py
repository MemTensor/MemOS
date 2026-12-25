"""Only the latest rejected decision plan can guide an unchanged retry."""

import json

from datetime import timedelta
from unittest.mock import Mock

import pytest

from memos.project_dbs.item import AddStage
from memos.project_memory import decision_status
from memos.project_memory.add_extraction import jsonable
from memos.project_memory.add_queue import Worker
from memos.project_memory.add_queue.steps import entries
from memos.project_memory.add_store import json_value
from memos.project_memory.config import S4Settings
from memos.project_memory.decision_status import judge_batch
from memos.project_memory.entry_checkpoint import checkpoints, decision_versions
from memos.project_memory.entry_quota import RetryQuota
from memos.project_memory.judge import Answer, ModelError
from tests.project_memory import test_add_runtime as queue
from tests.project_memory import test_decision_retained as partial
from tests.project_memory import test_decision_status as status
from tests.project_memory.test_decision_status import change, event


setup = status.setup


def test_only_latest_output_and_error_follow_the_same_window():
    old, new = [event("d1", 1)], [event("d3", 2)]
    extra = dict(change("d3", "active"), updated_content="pool", inherit_from=["d1"])
    replies = [
        {"actions": [change("d10", "active")]},
        {"actions": [extra]},
        {"actions": []},
        {"actions": [change("d11", "active")]},
        {"actions": [change("d3", "active")] * 2},
        {"actions": [change("d3", "active")]},
    ]
    hub = Mock()
    hub.write.side_effect = replies
    saved = {}
    for _ in range(2):
        with checkpoints(saved, saved.update), pytest.raises(ModelError):
            judge_batch(hub, old, new)
        saved = json.loads(json.dumps(saved))
    with checkpoints(saved, saved.update):
        assert set(judge_batch(hub, old, new)) == {"d3"}
    assert hub.write.call_count == 6
    first, *later = hub.write.call_args_list
    assert "validation_error" not in first.args[2]
    for call, previous in zip(later, replies[:-1], strict=True):
        _, prompt, inputs = call.args
        assert inputs["previous_actions"] == previous["actions"]
        assert prompt.count("Correct the previous validation error") == 1
    errors = [call.args[2]["validation_error"] for call in later]
    assert all(word in errors[0] for word in ("d10", "d1", "d3"))
    assert all(word in errors[1] for word in ("d3", "archived", "updated_content", "inherit_from"))
    assert "missing" in errors[2] and "d11" in errors[3] and "duplicate" in errors[4]
    assert "previous_actions" not in str(saved)


@pytest.mark.parametrize("changed", ["history", "new", "version", "mapping", "matches", "partial"])
def test_changed_inputs_restart_without_feedback(changed):
    old, new = [event("d0", 1)], [event("d1", 2)]
    saved = {}
    matches = {"d1": [{"id": "d0"}]}
    hub = Mock()
    hub.write.return_value = {"actions": []}
    labels = {"old": "d0", "draft": "d1"}
    versions = {"old": (0, None, 1)}
    with (
        checkpoints({}, saved.update),
        decision_versions(labels, versions),
        pytest.raises(ModelError),
    ):
        judge_batch(hub, old, new, history_matches=matches)
    if changed == "history":
        old[0]["content"] = "new rule"
    elif changed == "new":
        new[0]["quote"] = "new quote"
    elif changed == "version":
        versions["old"] = (0, None, 2)
    elif changed == "mapping":
        labels = {"old": "d0", "other": "d1"}
    elif changed == "matches":
        matches["d1"][0]["relation"] = "possible_update"
    hub.write.return_value = {"actions": [change("d1", "active")], "partial_replacements": []}
    with checkpoints(saved, saved.update), decision_versions(labels, versions):
        judge_batch(
            hub, old, new, history_matches=matches, retained={} if changed == "partial" else None
        )
    assert "validation_error" not in hub.write.call_args.args[2]
    assert "previous_actions" not in str(saved)


def test_retry_carries_disputed_scope_across_claims():
    old, new, updates, split = partial._case()
    full = {"actions": partial._actions(updates), "partial_replacements": []}
    hub, saved = Mock(), {}
    hub.write.side_effect = [{**full, "partial_replacements": [split]}, full, full, full]
    for _ in range(2):
        with checkpoints(saved, saved.update), pytest.raises(ModelError, match="unverified"):
            judge_batch(hub, [old], [new], retained={})
    assert hub.write.call_args_list[1].args[2]["previous_partial_replacements"] == [split]
    assert hub.write.call_args_list[2].args[2]["previous_partial_replacements"] == []


def test_inline_selection_is_feedback_only():
    hub, saved = Mock(), {}
    hub.write.return_value = {"selection": {"bad": []}, "actions": [], "debug": "private"}
    for _ in range(2):
        with checkpoints(saved, saved.update), pytest.raises(ModelError):
            judge_batch(
                hub,
                [event("d0", 1)],
                [event("d1", 2)],
                history_matches={"d1": [{"id": "d0", "pending": True}]},
            )
    assert hub.write.call_args_list[2].args[2]["previous_selection"] == {"bad": []}
    assert "private" not in str(saved)


def test_validated_window_is_skipped_without_losing_later_feedback():
    drafts = [event(f"d{i}", i + 1) for i in range(13)]
    first = {"actions": [change(row["id"], "active") for row in drafts[:12]]}
    hub, saved = Mock(), {}
    hub.write.side_effect = [
        first,
        {"actions": []},
        {"actions": [change("d13", "active")]},
        {"actions": [change("d12", "active")]},
    ]
    with checkpoints(saved, saved.update), pytest.raises(ModelError):
        judge_batch(hub, [], drafts)
    with checkpoints(saved, saved.update):
        assert len(judge_batch(hub, [], drafts)) == 13
    assert hub.write.call_count == 4
    assert hub.write.call_args.args[2]["previous_actions"] == [change("d13", "active")]


def test_malformed_field_cannot_poison_checkpoint():
    hub, saved = Mock(), {}
    hub.write.return_value = {"actions": [change("bad\x00id", "active")]}
    with checkpoints(saved, saved.update), pytest.raises(ModelError):
        judge_batch(hub, [], [event("d0", 1)])
    assert "\\u0000" not in json.dumps(saved)
    hub.write.return_value = {"actions": [change("d0", "active")]}
    with checkpoints(saved, saved.update):
        judge_batch(hub, [], [event("d0", 1)])
    assert "unknown action ID" in hub.write.call_args.args[2]["validation_error"]


@pytest.mark.parametrize(("recover", "bump_version"), [(True, False), (False, False), (True, True)])
def test_claims_refresh_recall_and_carry_feedback_until_recovery_or_quota_exhaustion(
    setup, monkeypatch, recover, bump_version
):
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_STATUS_TOP_K", "16")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_SELECT", "true")
    monkeypatch.setenv("PROJECT_MEMORY_DECISION_PARTIAL", "true")
    # Keep the guaranteed retries and disable optional retries, independent of
    # quota accumulated by unrelated tests in the same process.
    policy = S4Settings(retry_ratio=0.0)
    monkeypatch.setattr(entries, "quota", RetryQuota(policy))
    store, _, _, _, space, project = setup
    prior = status.stage(store, space, "prior", 1, "pool size")
    status.commit(store, status.prepare(store, prior, status.active))
    recall = Mock(wraps=decision_status.retrieve_candidates)
    monkeypatch.setattr(decision_status, "retrieve_candidates", recall)
    plan = status.stage(store, space, "batch", 2, "pool timeout")
    with store.transaction() as cur:
        cur.execute(
            "UPDATE add_jobs SET organize_result=organize_result || %s WHERE episode_id='batch'",
            (json_value({"topic_plan": jsonable(plan)}),),
        )
    calls = []

    def write(scope, prompt, inputs):
        assert scope == "dec.status"
        calls.append(inputs)
        key = (
            inputs["new_decisions"][0]["id"]
            if recover and len(calls) == 6
            else f"d{10 + len(calls)}"
        )
        return {"actions": [change(key, "active")], "partial_replacements": []}

    # Recover on call six or consume all guaranteed rounds, then claim once
    # more to verify the budget gate runs before recall and model calls.
    rounds = 3 if recover else 1 + policy.guaranteed_retries
    for index in range(rounds + int(not recover)):
        hub = Mock()
        hub.judge.return_value = {
            "d1": Answer("d1", "matched"),
            "d1:d0": Answer("d1:d0", "unclear:d0.c1"),
        }
        hub.write.side_effect = write
        runtime = queue._runtime(store, project, hub)
        step = next(s for s in runtime.steps if s.stage == AddStage.ORGANIZE_ENTRIES)
        lease = timedelta(seconds=600)
        with store.transaction() as cur:
            cur.execute("UPDATE add_jobs SET next_retry_time=NULL WHERE episode_id='batch'")
            if index == 1 and bump_version:
                cur.execute(
                    "UPDATE project_entries SET version=version+1,"
                    "extra=jsonb_set(extra, '{item_version}', '2') WHERE entry_type='decision'"
                )
        Worker(project, step, 1, lease).run_job(project.claim_job(step.stage, lease))
        episode = store.load_episode("batch")
        if index == rounds:
            hub.write.assert_not_called()
            assert recall.call_count == rounds
            assert episode["error"]["retry_exhausted"]
        else:
            assert hub.write.call_count == 2
            assert recall.call_count == index + 1
            if not recover or index < rounds - 1:
                assert episode["stage"] == 4
    assert len(calls) == 2 * rounds
    assert episode["stage"] == (5 if recover else 6)
    if recover:
        assert "s4_checkpoint" not in episode["organize_result"]
    else:
        # The quota gate fails the job before the next write. The checkpoint
        # still contains the final rejected plan, never a validated result.
        assert episode["error"]["reason"] == "MODEL_CALL_FAILED"
        records = episode["organize_result"]["s4_checkpoint"]["records"]
        feedback = records["dec.status.retry"]["state"]["feedback"]
        last_id = f"d{10 + len(calls)}"
        assert feedback["previous_actions"] == [change(last_id, "active")]
        assert last_id in feedback["validation_error"]
    for index, inputs in enumerate(calls[1:], 1):
        assert inputs["existing_decisions"][0]["content"] == "pool size"
        if index == 2 and bump_version:
            assert "previous_actions" not in inputs and "validation_error" not in inputs
            continue
        assert inputs["previous_actions"] == [change(f"d{10 + index}", "active")]
        assert f"d{10 + index}" in inputs["validation_error"]
    with store.transaction() as cur:
        cur.execute("SELECT count(*) AS n FROM project_entries")
        assert cur.fetchone()["n"] == 1 + int(recover)
