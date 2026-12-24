"""Project Add observability without a database or model service."""

from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from memos.context.context import get_model_log_fields
from memos.embedders.base import log_embedding_call
from memos.llms.openai import OpenAILLM
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddJob, AddStage, JsonPart
from memos.project_memory import add_merge
from memos.project_memory.add_acceptance import AddAcceptance
from memos.project_memory.add_commit import EpisodeFenceError
from memos.project_memory.add_queue.steps.common import AddResult, AddStep
from memos.project_memory.add_queue.worker import Worker
from memos.project_memory.add_runtime import EpisodeAddRuntime
from memos.project_memory.entry_checkpoint import checkpoints
from memos.project_memory.judge import LLMBackend, ModelError, ModelOutputError, ModelRequestError


NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)


@pytest.fixture
def job():
    return AddJob(
        episode_id="ep",
        space_id="sp",
        conversation_key="conv",
        user_id="u",
        task_ids=["task"],
        stage=AddStage.EXTRACT,
        lease_token="private-token",
        accept_time=NOW,
        update_time=NOW,
        organize_result={"close": {"at": (NOW + timedelta(seconds=10)).isoformat()}},
    )


@pytest.fixture
def worker(job):
    db = Mock()
    db.transaction.return_value = nullcontext()
    step = Mock(stage=job.stage)
    step.run.return_value = AddResult(
        target=AddStage.DONE, run_ms=123, usage=[{"calls": 2, "total_tokens": 45}]
    )
    # save fills the stage_done fields as AddStep does; the Worker logs them after the commit.
    step.save.side_effect = lambda tx, job, result: AddStep._record_done(step, Mock(), job, result)
    return Worker(db, step, 1, timedelta(minutes=5))


@pytest.fixture
def events():
    records = []

    def collect(biz, stage, **fields):
        records.append({"biz": biz, "stage": stage, **fields})

    with patch("memos.utils.timed_stage.emit_now", side_effect=collect):
        yield records
    assert "private-token" not in str(records)
    assert "private-text" not in str(records)
    assert all(r["biz"] == "project_add" for r in records)


def test_claim_logs_only_claimed_tasks(worker, job, caplog):
    worker._stopping = Mock()
    worker._stopping.is_set.side_effect = [False] * 4 + [True]
    worker.run_job = Mock()
    worker.db.claim_job.side_effect = [None, None, job, TimeoutError("private-text")]
    with patch("memos.project_memory.add_queue.worker.time") as clock, caplog.at_level("INFO"):
        # Empty polls, a 50 ms claim and a 10 ms error. Backoff is outside the timer.
        clock.perf_counter.side_effect = [0, 61, 62, 62.05, 63, 63.01]
        worker._loop()
    worker.run_job.assert_called_once_with(job)
    assert worker._stopping.wait.call_count == 3
    (success,) = [r.message for r in caplog.records if "event=job_claim" in r.message]
    assert "result=claimed" in success and "episode_id=ep" in success
    assert "stage=extract" in success and "duration_ms=50" in success.split()
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ["Project Add claim of stage 2 failed (TimeoutError)"]
    assert "private-text" not in caplog.text


@pytest.mark.parametrize("outcome", ["committed", "staged", "skipped"])
def test_completion_after_commit(worker, job, caplog, outcome):
    @contextmanager
    def transaction(**kwargs):
        yield None
        assert "event=stage_done" not in caplog.text
        assert "event=episode_finished" not in caplog.text

    worker.db.transaction = transaction
    if outcome == "committed":
        job.topic_ids = ["topic"]
    elif outcome == "staged":
        job.drafts = [JsonPart()]
    with caplog.at_level("INFO"):
        worker.run_job(job)
    (done,) = [r.message for r in caplog.records if "event=stage_done" in r.message]
    assert done.endswith(
        "stage=extract event=stage_done episode_id=ep attempt=0 run_ms=123 next_stage=done "
        f"outcome={outcome} calls=2 total_tokens=45"
    )
    finished = [r.message for r in caplog.records if "event=episode_finished" in r.message]
    assert len(finished) == 1 and "episode_id=ep" in finished[0]
    assert finished[0].endswith(
        f"event=episode_finished episode_id=ep accepted_at_ms={int(NOW.timestamp() * 1000)}"
    )
    assert "outcome=" not in finished[0]


def test_unfinished_stage_logs_pending_and_no_completion(worker, job, caplog):
    worker.step.run.return_value = AddResult(target=AddStage.ORGANIZE_TOPICS)
    with caplog.at_level("INFO"):
        worker.run_job(job)
    (done,) = [r.message for r in caplog.records if "event=stage_done" in r.message]
    assert "next_stage=organize_topics outcome=pending" in done
    assert "event=episode_finished" not in caplog.text


def test_rollback_does_not_report_success(worker, job, caplog):
    @contextmanager
    def rollback(**kwargs):
        yield None
        raise RuntimeError("private-text")

    worker.db.transaction = rollback
    with caplog.at_level("INFO"):
        worker.run_job(job)
    worker.db.fail_job.assert_called_once()
    assert "event=stage_done" not in caplog.text
    assert "event=episode_finished" not in caplog.text
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ["Project Add job ep failed in stage 2 (RuntimeError)"]


def test_split_does_not_log_child_or_completion(worker, job, caplog):
    job.stage = worker.step.stage = AddStage.SEGMENT
    worker.step.run.return_value = AddResult(
        target=AddStage.EXTRACT, data={"split": {"jobs": [job.model_copy()]}}
    )
    with caplog.at_level("INFO"):
        worker.run_job(job)
    worker.step.save.assert_called_once()
    assert "event=stage_ready" not in caplog.text and "event=episode_finished" not in caplog.text


@pytest.mark.parametrize(
    ("error", "attempt", "event"),
    [
        (ModelError("private-text"), 1, "job_retry"),
        (ValueError("private-text"), 0, None),
        (ModelError("private-text"), 2, "job_retry"),
        (ValueError("private-text"), 2, None),
    ],
)
def test_failure_is_logged_for_every_recorded_failure(worker, job, caplog, error, attempt, event):
    job.attempt = attempt
    worker.step.run.side_effect = error
    with caplog.at_level("INFO"):
        worker.run_job(job)
    assert not get_model_log_fields()
    assert "event=episode_finished" not in caplog.text
    assert "private-text" not in caplog.text and "private-token" not in caplog.text
    if event is None:
        assert "event=job_retry" not in caplog.text
        warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
        assert warnings == [f"Project Add job ep failed in stage 2 ({type(error).__name__})"]
    else:
        assert "Project Add job ep failed in stage" not in caplog.text
        (line,) = [r.message for r in caplog.records if f"event={event}" in r.message]
        assert "stage=extract" in line and "episode_id=ep" in line
        assert f"attempt={attempt}" in line and type(error).__name__ in line


@pytest.mark.parametrize("attempt", [0, 2])
def test_unexpected_failure_logs_one_warning(worker, job, caplog, attempt):
    job.attempt = attempt
    worker.step.run.side_effect = ValueError("private-text")
    with caplog.at_level("INFO"):
        worker.run_job(job)
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ["Project Add job ep failed in stage 2 (ValueError)"]
    assert "event=job_retry" not in caplog.text
    assert "private-text" not in caplog.text


@pytest.mark.parametrize("method", ["advance_job", "retry_job", "fail_job"])
def test_lost_lease_is_not_a_completion(worker, job, method, caplog):
    if method != "advance_job":
        worker.step.run.side_effect = ModelError() if method == "retry_job" else ValueError()
    getattr(worker.db, method).side_effect = LeaseLostError("private-text")
    with caplog.at_level("INFO"):
        worker.run_job(job)
    assert "event=episode_finished" not in caplog.text
    assert "event=job_retry" not in caplog.text
    assert "was taken over" not in caplog.text
    lost = [r.message for r in caplog.records if "event=lease_lost" in r.message]
    assert len(lost) == 1
    assert lost[0].endswith("stage=extract event=lease_lost episode_id=ep attempt=0")


def test_terminal_error_during_save(worker, job, caplog):
    def fail_save(tx, job, result):
        # As AddStep.save does: the job ends failed in the stage transaction.
        result.error = {"reason": "SPACE_CLEARED", "message": "private-text"}
        AddStep._record_done(worker.step, Mock(), job, result)

    worker.step.save.side_effect = fail_save
    with caplog.at_level("INFO"):
        worker.run_job(job)
    (done,) = [r.message for r in caplog.records if "event=stage_done" in r.message]
    assert "next_stage=failed outcome=failed" in done
    assert "reason=SPACE_CLEARED" in done.split()
    assert "event=episode_finished" not in caplog.text and "private-text" not in caplog.text


class FencedStep(AddStep):
    """A real stage whose write is refused because the Space was cleared."""

    stage = AddStage.EXTRACT

    def work(self, job):
        return AddResult(target=AddStage.ORGANIZE_TOPICS)

    def write(self, cur, tx, job, result):
        raise EpisodeFenceError("private-text")


def test_terminal_error_leaves_the_failed_fields_and_warns(job, caplog):
    step = FencedStep(Mock(), SimpleNamespace(store=Mock(schema_name="test")))
    result = step.run(job)
    with (
        patch(
            "memos.project_memory.add_queue.steps.common.add_cursor",
            return_value=nullcontext(Mock()),
        ),
        caplog.at_level("INFO"),
    ):
        step.save(Mock(), job, result)
    assert result.log_fields["next_stage"] == "failed"
    assert result.log_fields["outcome"] == "failed"
    assert result.log_fields["reason"] == "SPACE_CLEARED"
    assert "private-text" not in str(result.error)
    assert "private-text" not in caplog.text
    warnings = [r.message for r in caplog.records if r.levelname == "WARNING"]
    assert warnings == ["Project Add job ep ends failed in stage 2 (SPACE_CLEARED)"]


@pytest.mark.parametrize("method", ["close_open", "close_due"])
def test_episode_closure(method, events):
    cursor, store, db = Mock(), Mock(), Mock()
    store.transaction.return_value = nullcontext(cursor)
    db.close_due_episodes.return_value = db.close_open_episodes.return_value = ["ep"]
    cursor.fetchall.return_value = [{"episode_id": "ep", "reason": "idle"}]
    acceptance = AddAcceptance(store, clock=lambda: NOW + timedelta(seconds=5), db=db)
    assert (acceptance.close_open("sp") if method == "close_open" else acceptance.close_due()) == [
        "ep"
    ]
    assert events == [
        {
            "biz": "project_add",
            "stage": "episode_open",
            "event": "episode_closed",
            "episode_id": "ep",
            "close_reason": "idle",
        }
    ]


def test_model_timers_inherit_stage_and_scope_and_reset(worker, job):
    @log_embedding_call
    def embed(self, texts):
        return []

    llm = Mock()
    llm.config.model_name_or_path = "model"
    llm._build_request_body.return_value = {"model": "model"}
    llm._parse_response.return_value = '{"ok": true}'
    llm.generate = OpenAILLM.generate.__get__(llm)

    def run(job):
        assert LLMBackend(llm)._call("dec.status", "", "prompt") == {"ok": True}
        embed(None, ["private-text"])
        return AddResult(target=AddStage.DONE)

    worker.step.run.side_effect = run
    with (
        patch("memos.llms.openai.rate_limit.create_completion", return_value=Mock(usage=None)),
        patch("memos.utils.logger.info") as logs,
        patch("memos.embedders.base.logger.info") as embeddings,
    ):
        worker.run_job(job)
        llm.generate([])
        embed(None, ["private-text"])
    timers = [c.args[0] for c in logs.call_args_list if "[TIMER_WITH_STATUS]" in c.args[0]]
    assert len(timers) == 2
    assert "scope=dec.status" in timers[0]
    assert "scope=" not in timers[1]
    messages = [c.args[0] % c.args[1:] for c in embeddings.call_args_list]
    for project, personal in (timers, messages):
        assert "scene=extract" in project and "episode_id=ep" in project
        assert "scene=" not in personal and "episode_id=" not in personal
    assert "private-text" not in str(messages)


def test_runtime_model_scenes():
    runtime = Mock()
    scenes = []

    def capture(*args):
        scenes.append(get_model_log_fields()["scene"])
        return True

    runtime._after_commit.side_effect = capture
    runtime._backing_off.side_effect = capture
    runtime._stopped.is_set.side_effect = [False, True]
    runtime.vectors.backfill.side_effect = capture
    EpisodeAddRuntime.accept(runtime, SimpleNamespace(messages=[]))
    EpisodeAddRuntime._run_timer(runtime)
    EpisodeAddRuntime.form_space(runtime, "sp")
    assert scenes == ["add", "backfill", "formation"]
    assert not get_model_log_fields()


def test_close_on_accept_keeps_closed_episode_ids(events):
    store = Mock(schema_name="test")
    cursor = Mock(rowcount=1)
    cursor.fetchall.return_value = [{"id": "sp", "project_id": "p"}]
    cursor.fetchone.side_effect = [
        {"last_seq": 0, "last_turn": 0},
        None,
        {"previous_episode_id": None},
    ]

    store.transaction.return_value = nullcontext(cursor)
    request = SimpleNamespace(
        user_id="u", space_ids=["sp"], messages=[{"role": "user", "content": "test"}]
    )
    with patch("memos.project_memory.add_acceptance.insert_message_rows"):
        accepted = AddAcceptance(store, clock=lambda: NOW).accept(request)
    assert [event["episode_id"] for event in events] == accepted.closed_episode_ids
    assert events[0]["close_reason"] == "no_conversation"


def test_close_matching_no_open_job_logs_no_closure(events):
    store = Mock(schema_name="test")
    cursor = Mock(rowcount=0)  # another request closed it first: nothing to report here
    cursor.fetchall.return_value = [{"id": "sp", "project_id": "p"}]
    cursor.fetchone.side_effect = [
        {"last_seq": 0, "last_turn": 0},
        None,
        {"previous_episode_id": None},
    ]

    store.transaction.return_value = nullcontext(cursor)
    request = SimpleNamespace(
        user_id="u", space_ids=["sp"], messages=[{"role": "user", "content": "test"}]
    )
    with patch("memos.project_memory.add_acceptance.insert_message_rows"):
        accepted = AddAcceptance(store, clock=lambda: NOW).accept(request)
    assert len(accepted.closed_episode_ids) == 1
    assert events == []


@pytest.mark.parametrize("retry", [True, False])
def test_unpersisted_failure_emits_no_transition(worker, job, caplog, retry):
    worker.step.run.side_effect = ModelError() if retry else ValueError()
    worker.db.fail_job.side_effect = worker.db.retry_job.side_effect = TimeoutError()
    with caplog.at_level("INFO"):
        worker.run_job(job)
    assert "event=job_retry" not in caplog.text
    assert "event=episode_finished" not in caplog.text
    # The failure warning is still logged even though the state could not be recorded.


def test_deferred_work_has_no_exception_or_failure_event(worker, job, caplog):
    from memos.project_memory.add_queue.steps.common import RetryLater

    worker.step.run.return_value = AddResult(
        target=job.stage, retry=RetryLater(timedelta(seconds=1), "ATTACHMENTS_PENDING")
    )
    with caplog.at_level("INFO"):
        worker.run_job(job)
    worker.db.retry_job.assert_called_once()
    assert worker.db.retry_job.call_args.args[2] is None
    assert worker.db.retry_job.call_args.kwargs["count_attempt"] is False
    assert "error_type" not in caplog.text and "job_retry" not in caplog.text
    worker.step.save.assert_not_called()


def test_repeated_s4_conflicts_keep_retrying(worker, job, events, caplog):
    from memos.project_memory.add_merge import StaleSnapshot
    from memos.project_memory.config import s4_settings

    job.stage = AddStage.ORGANIZE_ENTRIES
    job.attempt = s4_settings().max_retries
    worker._retry(job, timedelta(seconds=1), True, StaleSnapshot("moved"))
    assert worker.db.retry_job.call_args.args[2] is None
    assert "event=s4_retry_limit" in caplog.text
    assert "StaleSnapshot" not in str(events)
    assert events[-1]["event"] == "job_retry"


@pytest.mark.parametrize("error", [ConnectionError(), ModelError(), TimeoutError()])
def test_recoverable_errors_and_large_attempts_back_off_without_overflow(worker, job, error):
    job.attempt = 4096
    worker.step.run.side_effect = error
    worker.run_job(job)
    worker.db.fail_job.assert_not_called()
    assert timedelta(0) < worker.db.retry_job.call_args.args[1] <= timedelta(minutes=1)


def test_extract_provider_uses_remaining_stage_budget(worker, job):
    from memos.project_memory.entry_budget import remaining

    job.organize_result = JsonPart.model_validate(
        {"retry_clock": {"running": "prepare", "until": NOW.timestamp() + 5}}
    )
    seen = []
    worker.step.run.side_effect = lambda *_: seen.append(remaining()) or AddResult(
        target=AddStage.DONE
    )
    worker.run_job(job)
    assert 0 < seen[0] <= 5


@pytest.mark.parametrize(
    ("phase", "exception", "category"),
    [
        ("prepare", ModelError, "validation"),
        ("prepare", ModelOutputError, "parse"),
        ("prepare", ModelRequestError, "request"),
        ("prepare", TimeoutError, "stage_timeout"),
        ("prepare", add_merge.StaleSnapshot, "version_conflict"),
        ("write", RuntimeError, "storage"),
        ("write", ConnectionError, "storage"),
    ],
)
def test_correlates_phase_and_task_without_saving_exception_text(
    worker, job, phase, exception, category, caplog
):
    job.attempt = 1
    if phase == "write":
        worker.step.save.side_effect = exception("private-error")
    else:
        worker.step.run.side_effect = exception("private-error")
    with caplog.at_level("INFO"):
        worker.run_job(job)
    (line,) = [r.message for r in caplog.records if "event=stage_issue" in r.message]
    assert f"phase={phase}" in line and f"category={category}" in line
    assert "stage=extract" in line and "episode_id=ep" in line and "attempt=1" in line
    assert "task_id=task" in line and "private-" not in caplog.text
    if worker.db.retry_job.called:
        detail = worker.db.retry_job.call_args.args[2]
        if issubclass(exception, ModelError):
            assert detail["type"] == "ModelError"  # replay still recognizes the public reason
    else:
        detail = worker.db.fail_job.call_args.args[1]
    assert "private-error" not in str(detail)


def test_worker_context_follows_provider_and_resets(worker, job):
    captures = []

    def run(job):
        captures.append(get_model_log_fields().copy())
        return AddResult(target=AddStage.DONE)

    worker.step.run.side_effect = run
    job.attempt = 2
    for stage in (
        AddStage.SEGMENT,
        AddStage.EXTRACT,
        AddStage.ORGANIZE_TOPICS,
        AddStage.ORGANIZE_ENTRIES,
    ):
        job.stage = stage
        worker.run_job(job)
    assert len(captures) == 4
    for fields in captures:
        assert fields["task_id"] == "task" and fields["episode_id"] == "ep"
        assert fields["attempt"] == "2"
    assert not get_model_log_fields()


@pytest.mark.parametrize(
    ("kind", "op"), [("decision", "plan_status"), ("experience", "prepare_experiences")]
)
def test_per_lane_diagnostics_distinguish_invalid_output_from_outage(monkeypatch, kind, op, caplog):
    monkeypatch.setattr(add_merge, op, Mock(side_effect=ModelOutputError("private-output")))
    episode = {
        "space_id": "sp",
        "id": "ep",
        "drafts": [{"draft_id": "draft", "kind": kind, "authors": ["test"], "content": "test"}],
    }
    plan = {
        "space_id": "sp",
        "episode_id": "ep",
        "staging": {},
        "formation": None,
        "assignments": [],
        "staged_updates": [],
        "warnings": [],
        "staging_episode": episode,
    }
    with checkpoints({}, Mock()), caplog.at_level("INFO"):
        changes = add_merge.prepare_merge(Mock(), plan)
    assert changes["model_failures"][0]["reason"] == "model_call_failed"
    assert f"scope=merge.{kind}" in caplog.text and "category=parse" in caplog.text
    assert "count=1" in caplog.text and "private-output" not in caplog.text


def test_metadata_and_segment_fallback_include_the_failed_operation(caplog):
    from memos.project_memory.add_boundary import judge_segment
    from tests.project_memory.test_add_metadata import Writer, _episodes, _topic

    hub = Mock()
    hub.judge.side_effect = ModelError("private-error")
    with caplog.at_level("INFO"):
        judge_segment(hub, [{}, {}], 0, None)
        add_merge.topic_metadata(
            Writer(ModelRequestError("private-http"), {"foo": "private-answer"}),
            _topic(),
            _episodes(),
        )
    assert "scope=episode.switch" in caplog.text
    lines = [r.message for r in caplog.records if "scope=episode.metadata" in r.message]
    assert "category=request" in lines[0] and "action=retry" in lines[0]
    assert "category=validation" in lines[1] and "action=fallback" in lines[1]
    assert "private-" not in caplog.text


@pytest.mark.parametrize(
    ("exc", "category"),
    [
        (ModelError, "validation"),
        (ModelOutputError, "parse"),
        (ModelRequestError, "request"),
        (TimeoutError, "stage_timeout"),
    ],
)
def test_s4_keeps_the_failure_category_in_the_durable_attempt(worker, job, exc, category):
    job.stage = AddStage.ORGANIZE_ENTRIES
    worker.step.run.side_effect = exc("sensitive")
    worker.run_job(job)
    call = worker.db.retry_job.call_args
    assert call.args[2]["reason"] == "MODEL_CALL_FAILED"
    assert call.kwargs["entry_run"]["category"] == category
    assert "sensitive" not in str(call)


def test_selection_diagnostic_identifies_the_pair_kind_and_position_without_payload(caplog):
    from memos.project_memory.decision_select import status_matches

    inputs = {
        "history_candidates": {"d2": ["d0"]},
        "history_clauses": {"d0": {"d0.c1": "private clause"}},
        "existing_decisions": [{"id": "d0", "status": 0}, {"id": "d1", "status": 2}],
        "new_decisions": [{"id": "d2"}, {"id": "d3"}],
    }
    status_matches(
        inputs,
        {
            "d2": "none",
            "d2:d1": "private choice",
            "d2:d3": "private choice",
            "d2:private-key": "private choice",
        },
        [],
    )
    assert "category=objection_target" in caplog.text and "index=1" in caplog.text
    assert "category=same_batch_target" in caplog.text and "index=2" in caplog.text
    assert "category=unknown_target" in caplog.text and "index=3" in caplog.text
    assert "private" not in caplog.text
