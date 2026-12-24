"""PostgreSQL-only: the Add queue framework (Worker, AddQueue, QueueSettings) with fake steps."""

import os
import threading
import time
import uuid

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest

from memos.project_dbs.item import AddStage, JsonPart
from memos.project_memory.add_queue import AddQueue, BaseStep, QueueSettings, StepResult, Worker
from memos.project_memory.add_queue.steps import (
    EntryStep,
    ExtractStep,
    SegmentStep,
    StepContext,
    TopicStep,
)
from tests.project_dbs.conftest import pg_conn, pg_db  # noqa: F401
from tests.project_dbs.test_add_jobs import add_job, job_row
from tests.project_memory.helpers import reset_project_hooks


LEASE = timedelta(minutes=5)


@pytest.fixture(autouse=True)
def no_other_jobs(pg_db):  # noqa: F811
    """Claims are schema-wide: start every test without jobs left by others."""
    with pg_db._tx() as cur:
        cur.execute("DELETE FROM project_memory.add_jobs")


@pytest.fixture
def space(pg_db):  # noqa: F811
    space = pg_db.create_space(f"queue-{uuid.uuid4().hex}", "s")
    yield space.id
    pg_db.delete_space(space.id)


@dataclass
class SummaryResult(StepResult):
    summary: str = ""


class FakeExtract(BaseStep):
    """S2 stand-in: sets job fields in run, writes the Episode summary in save."""

    stage = AddStage.EXTRACT

    def __init__(self, db, *, fail_run=False, fail_save=False):
        super().__init__(db)
        self.fail_run = fail_run
        self.fail_save = fail_save
        self.saved = []

    def run(self, job):
        if self.fail_run:
            raise RuntimeError("model down")
        job.drafts = [JsonPart.model_validate({"draft": job.episode_id})]
        return SummaryResult(AddStage.ORGANIZE_TOPICS, summary=f"sum {job.episode_id}")

    def save(self, tx, job, result):
        self.db.update_episode(tx, job.episode_id, result.summary, None)
        if self.fail_save:
            raise RuntimeError("save broke")
        self.saved.append(job.episode_id)


def summary_of(pg_db, episode_id):  # noqa: F811
    with pg_db._tx() as cur:
        cur.execute(
            "SELECT episode_summary FROM project_memory.episodes WHERE id = %s", (episode_id,)
        )
        return cur.fetchone()[0]


def claim(pg_db):  # noqa: F811
    return pg_db.claim_job(AddStage.EXTRACT, LEASE)


def test_run_job_advances_with_the_job_fields_and_the_business_writes(pg_db, space):  # noqa: F811
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    step = FakeExtract(pg_db)
    Worker(pg_db, step, 1, LEASE).run_job(claim(pg_db))

    stage, outcome, attempt, token, leased, error, drafts, *_ = job_row(pg_db, episode)
    # In stage 3 the derived outcome is pending; only a finished job has committed/staged.
    assert (stage, outcome, attempt, token, leased, error) == (3, "pending", 0, None, False, None)
    assert drafts == [{"draft": episode}]  # set on the job in run, written by advance_job
    assert summary_of(pg_db, episode) == f"sum {episode}"
    assert step.saved == [episode]


def test_a_failed_save_rolls_the_stage_back_and_counts(pg_db, space):  # noqa: F811
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    Worker(pg_db, FakeExtract(pg_db, fail_save=True), 1, LEASE).run_job(claim(pg_db))

    stage, outcome, attempt, token, leased, error, drafts, *_ = job_row(pg_db, episode)
    assert (stage, outcome, attempt, token, leased) == (2, "pending", 1, None, False)
    assert error == {"type": "RuntimeError", "message": "RuntimeError"}
    assert drafts == []
    assert summary_of(pg_db, episode) is None  # the save before the error rolled back


def test_the_third_failure_marks_the_job_failed(pg_db, space):  # noqa: F811
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    worker = Worker(pg_db, FakeExtract(pg_db, fail_run=True), 1, LEASE)
    for attempt in (1, 2, 3):
        worker.run_job(claim(pg_db))
        assert job_row(pg_db, episode)[:3] == (
            6 if attempt == 3 else 2, "failed" if attempt == 3 else "pending", attempt
        )  # fmt: skip
    assert claim(pg_db) is None  # a failed job is not claimed again


class RetryingExtract(FakeExtract):
    """S2 stand-in whose run raises the retry the caller chose."""

    def __init__(self, db, error):
        super().__init__(db)
        self.error = error

    def run(self, job):
        if isinstance(self.error, StepResult):
            return self.error
        raise self.error


def retry_row(pg_db, episode_id):  # noqa: F811
    with pg_db._tx() as cur:
        cur.execute(
            """SELECT stage, attempt, lease_token, error, next_retry_time > now()
               FROM project_memory.add_jobs WHERE episode_id = %s""",
            (episode_id,),
        )
        return cur.fetchone()


def test_a_retry_later_waits_without_counting_an_attempt(pg_db, space):  # noqa: F811
    from memos.project_memory.add_queue.steps.common import AddResult, RetryLater

    episode = add_job(pg_db, space, AddStage.EXTRACT)
    step = RetryingExtract(
        pg_db, AddResult(target=AddStage.EXTRACT, retry=RetryLater(timedelta(minutes=1), "ct_jobs"))
    )
    Worker(pg_db, step, 1, LEASE).run_job(claim(pg_db))

    stage, attempt, token, error, delayed = retry_row(pg_db, episode)
    assert (stage, attempt, token, delayed) == (2, 0, None, True)
    assert error is None
    with pg_db._tx() as cur:
        cur.execute(
            "SELECT count(error) FROM project_memory.add_jobs WHERE episode_id=%s", (episode,)
        )
        assert cur.fetchone()[0] == 0  # JSON null still counts as an error to SQL dashboards.
    assert claim(pg_db) is None  # not claimable before next_retry_time


def test_a_model_error_retries_with_an_attempt(pg_db, space):  # noqa: F811
    from memos.project_memory.judge import ModelError

    episode = add_job(pg_db, space, AddStage.EXTRACT)
    Worker(pg_db, RetryingExtract(pg_db, ModelError("model down")), 1, LEASE).run_job(claim(pg_db))

    stage, attempt, token, error, delayed = retry_row(pg_db, episode)
    assert (stage, attempt, token, delayed) == (2, 1, None, True)
    assert error["type"] == "ModelError"


def test_a_version_conflict_retries_with_an_attempt(pg_db, space):  # noqa: F811
    from memos.project_memory.add_commit import StaleSnapshot

    episode = add_job(pg_db, space, AddStage.EXTRACT)
    Worker(pg_db, RetryingExtract(pg_db, StaleSnapshot("changed")), 1, LEASE).run_job(claim(pg_db))

    stage, attempt, token, error, delayed = retry_row(pg_db, episode)
    assert (stage, attempt, token, delayed) == (2, 1, None, True)
    assert error is None


def test_a_concurrent_formation_reclaims_s3_without_an_attempt(pg_db, space):  # noqa: F811
    from memos.project_memory.add_merge import StaleSnapshot
    from memos.project_memory.add_queue.steps.common import AddResult

    episode = add_job(pg_db, space, AddStage.ORGANIZE_TOPICS)
    step = Mock(stage=AddStage.ORGANIZE_TOPICS)
    step.run.return_value = AddResult(AddStage.ORGANIZE_ENTRIES)
    step.save.side_effect = StaleSnapshot("formation moved")
    job = pg_db.claim_job(AddStage.ORGANIZE_TOPICS, LEASE)
    Worker(pg_db, step, 1, LEASE).run_job(job)
    assert retry_row(pg_db, episode) == (3, 0, None, None, True)


def test_s2_waits_for_pending_attachments():
    from datetime import timedelta as delay

    from pytest import raises

    from memos.project_memory.add_queue.steps import extract as extract_module
    from memos.project_memory.add_queue.steps.common import RetryLater

    parser = SimpleNamespace(claim_seconds=120)
    step = ExtractStep(Mock(), SimpleNamespace(attachments=parser, store=Mock()))
    job = SimpleNamespace(episode_id="ep", organize_result=None)
    with (
        patch.object(extract_module, "ensure_attachments", return_value=2),
    ):
        result = step.work(job)
    assert isinstance(result.retry, RetryLater)
    assert result.retry.delay == delay(seconds=30)
    from memos.project_memory.add_commit import EpisodeFenceError

    with patch.object(extract_module, "ensure_attachments", return_value=0):
        step.ctx.store.load_episode = Mock(return_value=None)
        with raises(EpisodeFenceError):  # nothing pending: extraction goes on
            step.work(job)


def test_a_lost_lease_drops_the_result(pg_db, space):  # noqa: F811
    episode = add_job(pg_db, space, AddStage.EXTRACT)
    job = claim(pg_db)
    step = FakeExtract(pg_db)
    Worker(pg_db, step, 1, LEASE).run_job(job.model_copy(update={"lease_token": "taken"}))

    stage, outcome, attempt, token, *_ = job_row(pg_db, episode)
    assert (stage, outcome, attempt, token) == (2, "pending", 0, job.lease_token)
    assert summary_of(pg_db, episode) is None
    assert step.saved == []


def test_worker_threads_drain_the_stage_and_stop_promptly(pg_db, space):  # noqa: F811
    episodes = [add_job(pg_db, space, AddStage.EXTRACT, conversation=f"c{i}") for i in range(5)]
    worker = Worker(pg_db, FakeExtract(pg_db), 2, LEASE)
    worker.start()
    try:
        deadline = time.monotonic() + 10
        while any(job_row(pg_db, e)[0] != 3 for e in episodes):
            assert time.monotonic() < deadline, "jobs were not drained"
            time.sleep(0.05)
    finally:
        began = time.monotonic()
        worker.stop()
    assert time.monotonic() - began < 3  # idle waits are interrupted
    assert not [t for t in threading.enumerate() if t.name.startswith("project-add-s2")]


def test_settings_from_env(monkeypatch):
    assert QueueSettings.from_env().worker is True  # on unless switched off
    monkeypatch.setenv("PROJECT_MEMORY_ADD_WORKER", "false")
    assert QueueSettings.from_env().worker is False
    monkeypatch.setenv("PROJECT_MEMORY_ADD_WORKER", "true")
    monkeypatch.setenv("PROJECT_MEMORY_ADD_S3_THREADS", "5")
    monkeypatch.setenv("PROJECT_MEMORY_ADD_LEASE_SECONDS", "30")
    settings = QueueSettings.from_env()
    assert (settings.worker, settings.threads(AddStage.ORGANIZE_TOPICS), settings.lease_seconds) == (
        True, 5, 30
    )  # fmt: skip
    assert settings.threads(AddStage.SEGMENT) == 2
    with pytest.raises(ValueError):
        QueueSettings(s1_threads=0)
    monkeypatch.setenv("PROJECT_MEMORY_ADD_WORKER", " TRUE ")
    assert QueueSettings.from_env().worker is True
    for name, value in (("WORKER", "yes"), ("S1_THREADS", "abc"), ("LEASE_SECONDS", "1.5")):
        monkeypatch.setenv(f"PROJECT_MEMORY_ADD_{name}", value)
        with pytest.raises(ValueError, match=f"PROJECT_MEMORY_ADD_{name}"):
            QueueSettings.from_env()
        monkeypatch.delenv(f"PROJECT_MEMORY_ADD_{name}")


def test_queue_needs_one_step_per_stage_and_honours_the_switch(pg_db):  # noqa: F811
    ctx = StepContext(store=Mock(), hub=None)
    steps = [SegmentStep(pg_db, ctx), ExtractStep(pg_db, ctx), TopicStep(pg_db, ctx),
             EntryStep(pg_db, ctx)]  # fmt: skip
    with pytest.raises(ValueError, match="One step per stage"):
        AddQueue(pg_db, steps[:3], QueueSettings())
    with pytest.raises(ValueError, match="One step per stage"):
        AddQueue(pg_db, [*steps[:3], SegmentStep(pg_db, ctx)], QueueSettings())

    queue = AddQueue(pg_db, steps[::-1], QueueSettings(worker=False, s2_threads=3))
    assert [(w.step.stage, w.threads) for w in queue.workers] == [(1, 2), (2, 3), (3, 2), (4, 2)]
    queue.start()  # the switch is off: no threads
    assert all(w._executor is None for w in queue.workers)
    queue.stop()

    queue = AddQueue(pg_db, steps, QueueSettings(worker=True, s1_threads=1, s2_threads=1,
                                                 s3_threads=1, s4_threads=1))  # fmt: skip
    queue.start()  # no jobs in the table, so the skeleton steps are never run
    try:
        names = {t.name.rsplit("_", 1)[0] for t in threading.enumerate()}
        assert {f"project-add-s{i}" for i in (1, 2, 3, 4)} <= names
    finally:
        queue.stop()
    assert not [t for t in threading.enumerate() if t.name.startswith("project-add-s")]


class FlakyDB:
    """claim_job raises once, then hands out one job; fail_job raises too."""

    def __init__(self):
        self.claims = 0
        self.failed = []

    def claim_job(self, stage, lease, *, user_inflight_limit=None):
        self.claims += 1
        if self.claims == 1:
            raise RuntimeError("database down")
        if self.claims == 2:
            return SimpleNamespace(episode_id="ep", stage=stage, lease_token="t")
        return None

    @contextmanager
    def transaction(self, snapshot=True):
        yield None

    def fail_job(self, job, error):
        self.failed.append(error)
        raise RuntimeError("database down")


def test_the_loop_survives_claim_and_failure_errors():
    db = FlakyDB()
    settings = QueueSettings(idle_seconds=1, idle_max_seconds=1)
    worker = Worker(db, FakeExtract(db, fail_run=True), 1, LEASE, settings)
    worker.start()
    try:
        deadline = time.monotonic() + 5
        while db.claims < 5:
            assert time.monotonic() < deadline, "the loop stopped claiming"
            time.sleep(0.01)
    finally:
        worker.stop()
    assert db.failed == [{"type": "RuntimeError", "message": "RuntimeError"}]
    worker.start()  # a stopped worker starts again
    try:
        claims = db.claims
        deadline = time.monotonic() + 5
        while db.claims == claims:
            assert time.monotonic() < deadline, "the restarted worker does not claim"
            time.sleep(0.01)
    finally:
        worker.stop()


def test_bad_queue_settings_fail_the_plugin_before_anything_starts(monkeypatch):
    from memos.project_memory.plugin import CommunityProjectMemoryPlugin

    monkeypatch.setenv("PROJECT_MEMORY_ADD_S1_THREADS", "abc")
    plugin = CommunityProjectMemoryPlugin()
    plugin.on_load()
    shared = {"project_db": Mock(), "project_add_store": Mock()}  # no Redis or scheduler needed
    try:
        with patch("memos.project_memory.plugin.EpisodeAddRuntime") as runtime:
            with pytest.raises(ValueError, match="PROJECT_MEMORY_ADD_S1_THREADS"):
                plugin._build_service(shared)
            runtime.assert_not_called()
        assert plugin._runtime is None
    finally:
        reset_project_hooks()


def test_the_plugin_runs_add_on_the_queue_without_redis(monkeypatch):
    from memos.project_memory.plugin import CommunityProjectMemoryPlugin

    monkeypatch.setenv("PROJECT_MEMORY_ADD_WORKER", "false")
    plugin = CommunityProjectMemoryPlugin()
    plugin.on_load()
    shared = {"project_db": Mock(), "project_add_store": Mock(dim=3, schema_name="s")}
    try:
        plugin._build_service(shared)
        runtime = plugin._runtime
        assert [int(step.stage) for step in runtime.steps] == [1, 2, 3, 4]
        assert runtime.queue.settings.worker is False
        assert all(w._executor is None for w in runtime.queue.workers)  # switched off
        plugin.on_shutdown()
        assert plugin._runtime is None
    finally:
        reset_project_hooks()


def test_entry_worker_renews_until_commit(pg_db, space, record_property):  # noqa: F811
    """Set MEMOS_TEST_S4_LEASE_SECONDS=600 to exercise the production renewal cadence."""
    eid = add_job(pg_db, space, AddStage.ORGANIZE_ENTRIES)
    seconds = float(os.getenv("MEMOS_TEST_S4_LEASE_SECONDS", "1"))
    lease = timedelta(seconds=seconds)
    job = pg_db.claim_job(AddStage.ORGANIZE_ENTRIES, lease)
    step = Mock(stage=job.stage)
    release = threading.Event()
    started = time.monotonic()

    def slow(_):
        assert release.wait(seconds + 30)
        return StepResult(target=AddStage.DONE)

    step.run.side_effect = slow
    with (
        patch.object(pg_db, "renew_entry_job", wraps=pg_db.renew_entry_job) as renew,
        ThreadPoolExecutor(max_workers=1) as executor,
    ):
        future = executor.submit(Worker(pg_db, step, 1, lease).run_job, job)
        try:
            time.sleep(seconds + 0.25)
            assert not future.done()
            assert pg_db.claim_job(job.stage, lease) is None
            with pg_db._tx() as cur:
                cur.execute(
                    """SELECT lease_token, lease_until > clock_timestamp(), attempt
                       FROM project_memory.add_jobs WHERE episode_id = %s""",
                    (eid,),
                )
                assert cur.fetchone() == (job.lease_token, True, 0)
            assert renew.call_count >= 4
            record_property("renewals", renew.call_count)
            record_property("elapsed_seconds", round(time.monotonic() - started, 2))
        finally:
            release.set()
        future.result(timeout=10)
    step.save.assert_called_once()
    assert job_row(pg_db, eid)[0] == AddStage.DONE
    assert job_row(pg_db, eid)[3:5] == (None, False)


def test_entry_timeout_records_failure_only_under_lease(pg_db, space, monkeypatch):  # noqa: F811
    from memos.project_memory import entry_budget

    eid = add_job(pg_db, space, AddStage.ORGANIZE_ENTRIES)
    job = pg_db.claim_job(AddStage.ORGANIZE_ENTRIES, LEASE)
    monkeypatch.setattr(entry_budget, "MAX_SECONDS", 0.05)
    step = Mock(stage=job.stage)
    release = threading.Event()
    step.run.side_effect = lambda _: release.wait(1)
    try:
        Worker(pg_db, step, 1, LEASE).run_job(job)
    finally:
        release.set()
    assert job_row(pg_db, eid)[5]["reason"] == "MODEL_CALL_FAILED"
    assert not step.save.called
    events = pg_db.get_task_jobs("t")[0].stage_events
    assert events[-1].model_dump()["detail"]["applied"] is True


@pytest.mark.parametrize("late", ["success", "error", "checkpoint"])
def test_entry_takeover_discards_inflight_work(pg_db, space, late):  # noqa: F811
    from memos.project_memory import entry_checkpoint
    from memos.project_memory.add_store import PostgresAddStore
    from memos.project_memory.judge import ModelError

    store = PostgresAddStore({"embedding_dimension": 8}, pool=pg_db.pool)
    stage = AddStage.ORGANIZE_ENTRIES
    eid = add_job(pg_db, space, stage)
    original = pg_db.claim_job(stage, LEASE)
    started, release = threading.Event(), threading.Event()
    stale = Mock(stage=stage)

    def prepare(job):
        started.set()
        assert release.wait(10)
        if late == "error":
            raise ModelError("expired worker")
        if late == "checkpoint":
            with entry_checkpoint.online(store, job, {}):
                entry_checkpoint.memo("old", {}, lambda: {"late": True})
        return StepResult(target=AddStage.DONE)

    stale.run.side_effect = prepare
    with (
        patch("memos.project_memory.add_queue.worker.timed_stage.emit_now") as emit,
        ThreadPoolExecutor(max_workers=1) as pool,
    ):
        future = pool.submit(Worker(pg_db, stale, 1, LEASE).run_job, original)
        try:
            assert started.wait(5)
            with pg_db._tx() as cur:
                cur.execute(
                    "UPDATE project_memory.add_jobs SET lease_until=now()-interval '1s' WHERE episode_id=%s",
                    (eid,),
                )
            current = pg_db.claim_job(stage, LEASE)
            assert current.lease_token != original.lease_token
            with entry_checkpoint.online(store, current, {}):
                entry_checkpoint.memo("current", {}, lambda: {"ok": True})
            snapshot = job_row(pg_db, eid)
        finally:
            release.set()
        future.result(timeout=5)
        assert emit.call_args.kwargs["event"] == "lease_lost"
        assert emit.call_args.kwargs["applied"] is False
    assert job_row(pg_db, eid) == snapshot
    stale.save.assert_not_called()
    fresh = FakeExtract(pg_db)
    fresh.stage = stage
    fresh.run = Mock(return_value=SummaryResult(AddStage.DONE, summary="winner"))
    Worker(pg_db, fresh, 1, LEASE).run_job(current)
    assert summary_of(pg_db, eid) == "winner"
    assert job_row(pg_db, eid)[0] == AddStage.DONE


def _claim_in_child(ready):
    from memos.configs.project_db import PostgresProjectDBConfig
    from memos.project_dbs.postgres import PostgresProjectDB
    from memos.project_memory import entry_checkpoint
    from memos.project_memory.add_store import PostgresAddStore
    from tests.project_dbs.conftest import DIM, pg_kwargs

    kwargs = pg_kwargs()
    kwargs["db_name"] = kwargs.pop("dbname")
    db = PostgresProjectDB(
        PostgresProjectDBConfig(**kwargs, text_search_parser="simple", embedding_dimension=DIM)
    )
    store = PostgresAddStore({"embedding_dimension": DIM}, pool=db.pool)
    job = db.claim_job(AddStage.ORGANIZE_ENTRIES, timedelta(seconds=2))
    with entry_checkpoint.online(store, job, {}):
        entry_checkpoint.memo("dec.status", ["window"], lambda: {"validated": True})
    ready.set()
    threading.Event().wait(60)


def test_entry_worker_process_exit_resumes_only_after_expiry(pg_db, space):  # noqa: F811
    import multiprocessing

    from memos.project_memory import entry_checkpoint
    from memos.project_memory.add_store import PostgresAddStore

    stage = AddStage.ORGANIZE_ENTRIES
    eid = add_job(pg_db, space, stage)
    with pg_db._tx() as cur:
        cur.execute(
            "UPDATE project_memory.add_jobs SET organize_result='{}' WHERE episode_id=%s", (eid,)
        )
    ctx = multiprocessing.get_context("spawn")
    ready = ctx.Event()
    child = ctx.Process(target=_claim_in_child, args=(ready,))
    child.start()
    try:
        assert ready.wait(30)
        before = job_row(pg_db, eid)
        assert before[7]["s4_checkpoint"]["records"]
    finally:
        child.terminate()
        child.join(timeout=5)
    assert not child.is_alive()
    assert pg_db.claim_job(stage, LEASE) is None
    deadline = time.monotonic() + 5
    while not (replacement := pg_db.claim_job(stage, LEASE)):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert replacement.lease_token != before[3]
    assert replacement.organize_result.s4_expirations == 1
    store = PostgresAddStore({"embedding_dimension": 8}, pool=pg_db.pool)
    with entry_checkpoint.online(store, replacement, {}):
        cached = entry_checkpoint.memo("dec.status", ["window"], lambda: pytest.fail("replayed"))
        assert cached == {"validated": True}
    assert pg_db.claim_job(stage, LEASE) is None


def test_entry_renewal_respects_stage_user_limit_and_space_clear(pg_db, space):  # noqa: F811
    from memos.project_dbs.exceptions import LeaseLostError

    stage = AddStage.ORGANIZE_ENTRIES
    first = add_job(pg_db, space, stage)
    job = pg_db.claim_job(stage, LEASE, user_inflight_limit=1)
    second = add_job(pg_db, space, stage, conversation="next")
    with pytest.raises(ValueError):
        pg_db.renew_entry_job(job.model_copy(update={"stage": AddStage.ORGANIZE_TOPICS}), LEASE)
    with pytest.raises(ValueError):
        pg_db.renew_entry_job(job, timedelta())
    with pytest.raises(LeaseLostError):
        pg_db.renew_entry_job(job.model_copy(update={"episode_id": second}), LEASE)
    pg_db.renew_entry_job(job, LEASE)
    assert pg_db.claim_job(stage, LEASE, user_inflight_limit=1) is None
    assert job_row(pg_db, first)[3] == job.lease_token
    assert job_row(pg_db, second)[3] is None
    pg_db.clear_space(space)
    with pytest.raises(LeaseLostError):
        pg_db.renew_entry_job(job, LEASE)
    with pytest.raises(LeaseLostError):
        pg_db.advance_job(None, job, AddStage.DONE)
    assert pg_db.claim_job(stage, LEASE) is None


def test_partial_s4_retries_back_off_at_high_rounds_without_moving_deadline(
    pg_db,  # noqa: F811
    space,
    monkeypatch,
):
    from memos.project_memory.add_queue.steps import entries
    from memos.project_memory.add_queue.steps.common import AddResult

    eid = add_job(pg_db, space, AddStage.ORGANIZE_ENTRIES)
    with pg_db._tx() as cur:
        cur.execute(
            """UPDATE project_memory.add_jobs SET organize_result='{"retry":{"round":10000}}',
               update_time=now()-interval '7180 seconds' WHERE episode_id=%s""",
            (eid,),
        )
    job = pg_db.claim_job(AddStage.ORGANIZE_ENTRIES, LEASE)
    deadline = job.organize_result.retry_clock["until"]
    step = EntryStep(pg_db, StepContext(Mock(schema_name=pg_db.schema), None))
    step.work = Mock(
        return_value=AddResult(
            target=AddStage.DONE,
            data={
                "changeset": {
                    "draft_entries": {"d": {"kind": "decision", "entries": ["decision_a"]}}
                }
            },
        )
    )
    monkeypatch.setattr(
        entries,
        "commit_changeset",
        Mock(
            return_value={
                "topic_ids": [],
                "entries_failed": [{"entry_ids": ["decision_a"], "reason": "model_call_failed"}],
            }
        ),
    )
    Worker(pg_db, step, 1, LEASE).run_job(job)
    (current,) = pg_db.get_task_jobs("t")
    assert current.stage == AddStage.ORGANIZE_ENTRIES and current.attempt == 0
    assert current.organize_result.retry["round"] == 10001
    assert current.organize_result.retry_clock["until"] == deadline
    assert current.next_retry_time.timestamp() == pytest.approx(deadline, abs=0.001)
