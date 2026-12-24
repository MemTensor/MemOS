"""The Worker of one Add stage: a thread pool whose threads claim and run jobs."""

from __future__ import annotations

import random
import threading
import time

from datetime import timedelta
from typing import TYPE_CHECKING

from memos.context.context import ContextThreadPoolExecutor, model_log_context
from memos.log import get_logger
from memos.project_dbs.exceptions import (
    LeaseLostError,
    ProjectDBError,
    QueryAbortedError,
    UpdateConflictError,
    VersionConflictError,
)
from memos.project_dbs.item import AddStage
from memos.project_memory.add_commit import StaleSnapshot
from memos.project_memory.add_store import stage_name
from memos.project_memory.config import s4_settings
from memos.project_memory.entry_budget import guarded, retry_delay
from memos.project_memory.entry_hot import queues
from memos.project_memory.judge import ModelError, model_failure_category
from memos.utils import timed_stage

from .settings import QueueSettings
from .steps.common import AddResult, RetryLater, stage_error


if TYPE_CHECKING:
    from memos.project_dbs.base import BaseProjectDB
    from memos.project_dbs.item import AddJob

    from .base_step import BaseStep


logger = get_logger(__name__)

# Model and embedding services: back off by attempts; S4 conflicts: a few random seconds so
# Episodes that conflicted together do not read and conflict together again.
CONFLICT_RETRY_SECONDS = (s4_settings().wait_min_seconds, s4_settings().wait_max_seconds)


def _transient(error: Exception) -> bool:
    if (
        isinstance(
            error,
            ConnectionError
            | TimeoutError
            | QueryAbortedError
            | VersionConflictError
            | UpdateConflictError,
        )
        or type(error) is ProjectDBError
    ):
        return True
    try:
        from psycopg2 import InterfaceError, OperationalError
    except ImportError:
        return False
    return isinstance(error, InterfaceError | OperationalError)


def _stage_issue(job: AddJob, phase: str, error: Exception) -> None:
    if isinstance(error, StaleSnapshot):
        category = "version_conflict"
    elif isinstance(error, ModelError | TimeoutError):
        category = model_failure_category(error)
    elif phase == "write" or isinstance(error, ConnectionError | ProjectDBError):
        category = "storage"
    else:
        category = "prepare"
    # Only code location, never source lines, exception arguments or traceback locals.
    source = error.__traceback__
    while source and source.tb_next:
        source = source.tb_next
    timed_stage.emit_now(
        "project_add",
        stage_name(job.stage),
        event="stage_issue",
        phase=phase,
        category=category,
        task_id=(getattr(job, "task_ids", None) or ["-"])[0],
        episode_id=job.episode_id,
        attempt=getattr(job, "attempt", 0),
        error_type=type(error).__name__,
        operation=source.tb_frame.f_code.co_name if source else "-",
        line=source.tb_lineno if source else 0,
    )


def _error_detail(error: Exception | RetryLater) -> dict[str, str]:
    # Recovery keys on ModelError. Provider/driver messages may contain user input.
    name = type(error).__name__
    return {"type": "ModelError" if isinstance(error, ModelError) else name, "message": name}


class Worker:
    """Runs one stage with `threads` threads, each claiming jobs until stop()."""

    def __init__(
        self,
        db: BaseProjectDB,
        step: BaseStep,
        threads: int,
        lease: timedelta,
        settings: QueueSettings | None = None,
    ):
        if threads < 1:
            raise ValueError(f"A worker needs at least one thread, got {threads}")
        self.db = db
        self.step = step
        self.threads = threads
        self.lease = lease
        self.settings = settings or QueueSettings()
        self._stopping = threading.Event()
        self._executor: ContextThreadPoolExecutor | None = None
        # The executor joins its threads when the interpreter exits, before atexit handlers
        # run; signal the loops first so a process that never calls stop() can still exit.
        threading._register_atexit(self._stopping.set)

    def start(self) -> None:
        if self._executor is not None:
            return
        self._stopping.clear()
        self._executor = ContextThreadPoolExecutor(
            max_workers=self.threads, thread_name_prefix=f"project-add-s{int(self.step.stage)}"
        )
        for _ in range(self.threads):
            self._executor.submit(self._loop)
        logger.info("Project Add worker of stage %s started", int(self.step.stage))

    def stop(self) -> None:
        """Stop claiming and wait until each thread has finished its current job."""
        if self._executor is None:
            return
        self._stopping.set()
        self._executor.shutdown(wait=True, cancel_futures=True)
        self._executor = None
        logger.info("Project Add worker of stage %s stopped", int(self.step.stage))

    def _loop(self) -> None:
        stage = int(self.step.stage)
        idle = float(self.settings.idle_seconds)
        try:
            while not self._stopping.is_set():
                limit = self.settings.user_inflight_limit or None
                started = time.perf_counter()
                try:
                    job = self.db.claim_job(
                        self.step.stage,
                        self.lease,
                        user_inflight_limit=limit,
                    )
                except Exception as e:
                    logger.warning("Project Add claim of stage %s failed (%s)", stage,
                                   type(e).__name__)  # fmt: skip
                    job = None
                if job is None:
                    self._stopping.wait(idle * random.uniform(0.8, 1.2))
                    idle = min(idle * 2, float(self.settings.idle_max_seconds))
                    continue
                timed_stage.emit_now(
                    "project_add",
                    stage_name(stage),
                    event="job_claim",
                    result="claimed",
                    episode_id=job.episode_id,
                    duration_ms=round((time.perf_counter() - started) * 1000),
                )
                idle = float(self.settings.idle_seconds)
                self.run_job(job)
        except BaseException as e:
            # Nobody reads the future: say why this thread stopped claiming.
            logger.error("Project Add thread of stage %s exited (%s)", stage, type(e).__name__)
            raise

    def run_job(self, job: AddJob) -> None:
        """Run one claimed job: run, then advance and save in one transaction."""
        phase = "prepare"
        try:
            with model_log_context(
                scene=stage_name(job.stage),
                episode_id=job.episode_id,
                task_id=(getattr(job, "task_ids", None) or ["-"])[0],
                attempt=str(getattr(job, "attempt", 0)),
            ):
                clock = getattr(getattr(job, "organize_result", None), "retry_clock", {})
                seconds = (
                    clock["until"] - job.update_time.timestamp() if clock.get("running") else None
                )
                if job.stage == AddStage.ORGANIZE_ENTRIES:
                    # Give the preparation its own copy: a late callback must not mutate
                    # the owner's retry payload after the deadline.
                    pending = job.model_copy(deep=True)
                    result = guarded(
                        lambda: self.step.run(pending),
                        lambda: self.db.renew_entry_job(job, self.lease),
                        min(120.0, self.lease.total_seconds() / 5),
                        seconds=seconds,
                    )
                    job.organize_result, job.topic_ids = pending.organize_result, pending.topic_ids
                    job.drafts = pending.drafts
                elif job.stage == AddStage.EXTRACT:
                    # Model retries retain in-memory partial progress. A deadline or lost
                    # heartbeat leaves only the last fenced window in storage.
                    result = guarded(
                        lambda: self.step.run(job),
                        lambda: self.db.renew_extract_job(job, self.lease),
                        min(120.0, self.lease.total_seconds() / 5),
                        seconds=seconds,
                    )
                else:
                    result = self.step.run(job)
            if isinstance(result, AddResult) and result.retry:
                self._retry(job, result.retry.delay, False, result.retry)
                return
            phase = "write"
            try:
                with self.db.transaction(snapshot=False) as tx:
                    # Advance first: the lease is checked before any business write.
                    self.db.advance_job(tx, job, result.target)
                    self.step.save(tx, job, result)
            except Exception as exc:
                # A failed save rolls back its stage_done as well. Keep the work cost.
                if isinstance(result, AddResult):
                    exc.entry_run = {
                        "run_ms": result.run_ms,
                        "usage": result.usage,
                        "error": type(exc).__name__,
                    }
                raise
        except LeaseLostError:
            timed_stage.emit_now(
                "project_add",
                stage_name(job.stage),
                event="lease_lost",
                episode_id=job.episode_id,
                attempt=job.attempt,
                **({"applied": False} if job.stage == AddStage.ORGANIZE_ENTRIES else {}),
            )
        except StaleSnapshot as e:
            _stage_issue(job, phase, e)
            delay = timedelta(seconds=random.uniform(*CONFLICT_RETRY_SECONDS))
            self._retry(job, delay, job.stage != AddStage.ORGANIZE_TOPICS, e)
        except ModelError as e:
            _stage_issue(job, phase, e)
            delay = retry_delay(job.attempt)
            self._retry(job, delay, True, e)
        except Exception as e:
            _stage_issue(job, phase, e)
            logger.warning("Project Add job %s failed in stage %s (%s)", job.episode_id,
                           int(job.stage), type(e).__name__)  # fmt: skip
            if job.stage == AddStage.ORGANIZE_ENTRIES or _transient(e):
                self._retry(job, retry_delay(job.attempt), True, e)
            else:
                self._fail(job, e)
        else:
            # Only a committed stage is logged; a rolled-back one never happened.
            if result.log_fields:
                timed_stage.emit_now(
                    "project_add",
                    stage_name(job.stage),
                    event="stage_done",
                    episode_id=job.episode_id,
                    **result.log_fields,
                )
            if result.target == AddStage.DONE and getattr(result, "error", None) is None:
                timed_stage.emit_now(
                    "project_add",
                    stage_name(job.stage),
                    event="episode_finished",
                    episode_id=job.episode_id,
                    accepted_at_ms=int(job.accept_time.timestamp() * 1000),
                )

        finally:
            if job.stage == AddStage.ORGANIZE_ENTRIES:
                queues.release(job.space_id, job.lease_token)

    def _retry(
        self, job: AddJob, delay: timedelta, count_attempt: bool, error: Exception | RetryLater
    ) -> None:
        # A deferral that does not count as an attempt is not a failure: no error is stored.
        detail = (
            None if not count_attempt or isinstance(error, StaleSnapshot) else _error_detail(error)
        )
        try:
            if job.stage == AddStage.ORGANIZE_ENTRIES and count_attempt:
                reason = "PREPARE_FAILED"
                if isinstance(error, StaleSnapshot):
                    reason = "VERSION_CONFLICT"
                elif isinstance(error, ConnectionError | ProjectDBError):
                    reason = "STORE_UNAVAILABLE"
                elif isinstance(error, ModelError | TimeoutError):
                    reason = "MODEL_CALL_FAILED"
                detail = stage_error(job, reason, "项目记忆整理失败")
            run = getattr(error, "entry_run", {})
            if isinstance(error, ModelError | TimeoutError):
                # Keep the retry code consumed by recovery tools. The durable
                # stage event distinguishes a returned invalid plan from an outage.
                run = {**run, "category": model_failure_category(error)}
            if isinstance(error, RetryLater):
                run = {**run, "reason": error.reason}
            if isinstance(error, StaleSnapshot):
                run = {**run, "reason": "VERSION_CONFLICT"}
                run.pop("error", None)
                detail = None
            if (
                job.stage == AddStage.ORGANIZE_ENTRIES
                and count_attempt
                and job.attempt == s4_settings().max_retries
            ):
                logger.warning(
                    "Project Add event=s4_retry_limit episode_id=%s round=%d reason=%s",
                    job.episode_id,
                    job.attempt + 1,
                    reason,
                )
            self.db.retry_job(job, delay, detail, count_attempt=count_attempt, entry_run=run)
        except LeaseLostError:
            timed_stage.emit_now(
                "project_add",
                stage_name(job.stage),
                event="lease_lost",
                episode_id=job.episode_id,
                attempt=job.attempt,
                **({"applied": False} if job.stage == AddStage.ORGANIZE_ENTRIES else {}),
            )
        except Exception as e:
            logger.warning("Project Add job %s: recording the retry failed (%s)",
                           job.episode_id, type(e).__name__)  # fmt: skip
        else:
            timed_stage.emit_now(
                "project_add",
                stage_name(job.stage),
                event="job_deferred" if not count_attempt else "job_retry",
                episode_id=job.episode_id,
                attempt=job.attempt,
                **({"error_type": type(error).__name__} if detail else {}),
            )

    def _fail(self, job: AddJob, error: Exception) -> None:
        try:
            fields = {"entry_run": error.entry_run} if hasattr(error, "entry_run") else {}
            self.db.fail_job(job, _error_detail(error), **fields)
        except LeaseLostError:
            timed_stage.emit_now(
                "project_add",
                stage_name(job.stage),
                event="lease_lost",
                episode_id=job.episode_id,
                attempt=job.attempt,
            )
        except Exception as e:
            # Not recorded: the lease expires and the job is claimed again.
            logger.warning("Project Add job %s: recording the failure failed (%s)",
                           job.episode_id, type(e).__name__)  # fmt: skip
