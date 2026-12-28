"""The Worker of one Add stage: a thread pool whose threads claim and run jobs."""

from __future__ import annotations

import random
import threading
import time

from datetime import timedelta
from typing import TYPE_CHECKING

from memos.context.context import ContextThreadPoolExecutor, model_log_context
from memos.log import get_logger
from memos.project_dbs.exceptions import LeaseLostError, ProjectDBError
from memos.project_dbs.item import AddStage
from memos.project_dbs.pool import is_pool_busy, wait_for_capacity
from memos.project_memory.add_commit import StaleSnapshot
from memos.project_memory.add_store import add_cursor, stage_name
from memos.project_memory.config import s4_settings
from memos.project_memory.entry_budget import guarded
from memos.project_memory.entry_conflicts import emit, lock_space, rollback_progress
from memos.project_memory.entry_hot import queues
from memos.project_memory.entry_quota import exhausted
from memos.project_memory.entry_retry import failure_reason, provider_deadline, retry_delay
from memos.project_memory.judge import ModelError, ModelRequestError, model_failure_category
from memos.project_memory.publication_locks import publish_with_fallback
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
MODEL_RETRY_SECONDS = s4_settings().model_retry_seconds
CONFLICT_RETRY_SECONDS = (s4_settings().wait_min_seconds, s4_settings().wait_max_seconds)


def _stage_issue(job: AddJob, phase: str, error: Exception) -> None:
    if isinstance(error, StaleSnapshot):
        category = (
            "snapshot_changed" if job.stage == AddStage.ORGANIZE_ENTRIES else "version_conflict"
        )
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
                    with wait_for_capacity(min(30.0, s4_settings().pool_wait_seconds)):
                        job = self.db.claim_job(
                            self.step.stage,
                            self.lease,
                            user_inflight_limit=limit,
                        )
                except Exception as e:
                    if not is_pool_busy(e):
                        logger.warning(
                            "Project Add claim of stage %s failed (%s)", stage, type(e).__name__
                        )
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
        # Shared Add pool: leave time for heartbeats and a fenced release
        # even on short leases. Only checkout changes for earlier stages.
        with wait_for_capacity(
            min(s4_settings().pool_wait_seconds, self.lease.total_seconds() / 3)
        ):
            self._run_claimed(job)

    def _run_claimed(self, job: AddJob) -> None:
        phase = "prepare"
        try:
            with model_log_context(
                scene=stage_name(job.stage),
                episode_id=job.episode_id,
                task_id=(getattr(job, "task_ids", None) or ["-"])[0],
                attempt=str(getattr(job, "attempt", 0)),
            ):
                if job.stage == AddStage.ORGANIZE_ENTRIES:
                    # Give the preparation its own copy: a late callback must not mutate
                    # the owner's retry payload after the deadline.
                    pending = job.model_copy(deep=True)
                    result = guarded(
                        lambda: self.step.run(pending),
                        lambda: self.db.renew_entry_job(job, self.lease),
                        min(120.0, self.lease.total_seconds() / 5),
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
                    )
                else:
                    result = self.step.run(job)
            if isinstance(result, AddResult) and result.retry:
                self._retry(job, result.retry.delay, False, result.retry)
                return
            phase = "commit"

            def save(exclusive: bool) -> None:
                with self.db.transaction(snapshot=False) as tx:
                    if exclusive:
                        # The fallback must start before advance_job locks the owner.
                        with add_cursor(tx, self.step.store.schema_name) as cur:
                            lock_space(cur, job.space_id, job.episode_id, "commit_fallback")
                    self.db.advance_job(tx, job, result.target)
                    self.step.save(tx, job, result)

            try:
                if isinstance(result, AddResult) and "changeset" in result.data:
                    publish_with_fallback(result.data["changeset"], save)
                else:
                    save(False)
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
            delay = (
                retry_delay(job.attempt)
                if job.stage == AddStage.ORGANIZE_ENTRIES
                else timedelta(seconds=MODEL_RETRY_SECONDS * 2 ** max(0, job.attempt))
            )
            self._retry(job, delay, True, e, phase=phase)
        except Exception as e:
            if is_pool_busy(e):
                # Checkout, not a business attempt. Never spend model, storage
                # or conflict retries, even at an otherwise terminal attempt.
                delay = retry_delay(0)
                self._retry(job, delay, False, e, phase=phase)
                return
            _stage_issue(job, "write" if phase == "commit" else phase, e)
            logger.warning("Project Add job %s failed in stage %s (%s)", job.episode_id,
                           int(job.stage), type(e).__name__)  # fmt: skip
            if job.stage == AddStage.ORGANIZE_ENTRIES:
                self._retry(job, retry_delay(job.attempt), True, e, phase=phase)
            else:
                self._fail(job, e)
        else:
            # Only a committed stage is logged; a rolled-back one never happened.
            if isinstance(result, AddResult):
                emit(result.data.get("conflict_events", []))
            if result.log_fields:
                timed_stage.emit_now(
                    "project_add",
                    stage_name(job.stage),
                    event="stage_done",
                    episode_id=job.episode_id,
                    **result.log_fields,
                )
            if result.target == AddStage.DONE and getattr(result, "error", None) is None:
                if isinstance(result, AddResult) and result.after_commit is not None:
                    try:
                        result.after_commit()
                    except Exception as exc:
                        # The receipt is durable. The timer can pick it up on its next scan.
                        logger.warning("Project Add notification failed (%s)", type(exc).__name__)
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
        self,
        job: AddJob,
        delay: timedelta,
        count_attempt: bool,
        error: Exception | RetryLater,
        *,
        phase: str = "prepare",
    ) -> None:
        diagnostics = {}
        # A deferral that does not count as an attempt is not a failure: no error is stored.
        detail = (
            None
            if not count_attempt
            or job.stage == AddStage.ORGANIZE_ENTRIES
            or isinstance(error, StaleSnapshot)
            else _error_detail(error)
        )
        try:
            if job.stage == AddStage.ORGANIZE_ENTRIES and count_attempt:
                reason = (
                    "SNAPSHOT_CHANGED"
                    if isinstance(error, StaleSnapshot)
                    else failure_reason(error)
                )
                detail = stage_error(job, reason, "Project memory organization failed")
            run = getattr(error, "entry_run", {})
            if isinstance(error, ModelError | TimeoutError):
                run = {**run, "category": model_failure_category(error)}
            if isinstance(error, RetryLater):
                run = {**run, "reason": error.reason}
            elif not count_attempt and is_pool_busy(error):
                diagnostics = {
                    "reason": "POOL_BUSY",
                    "wait_phase": phase,
                    "retry_delay_ms": round(delay.total_seconds() * 1000),
                }
                run = {k: run[k] for k in ("run_ms", "usage") if k in run}
                run.update(diagnostics)
            if isinstance(error, StaleSnapshot):
                run = {
                    **run,
                    "reason": "SNAPSHOT_CHANGED"
                    if job.stage == AddStage.ORGANIZE_ENTRIES
                    else "VERSION_CONFLICT",
                }
                run.pop("error", None)
                detail = None
            if job.stage == AddStage.ORGANIZE_ENTRIES and count_attempt:
                # Rolled-back transactions never published a modification.
                # Existing conflicts must not spend the model or store budget.
                used = job.attempt
                last = used >= s4_settings().max_retries
                if isinstance(error, StaleSnapshot):
                    used, started, last = rollback_progress(job)
                    # Persist an event without charging the preparation failure budget.
                    count_attempt = last
                    diagnostics = {
                        "reason": reason,
                        "snapshot_attempt": used + 1,
                        "s4_started_at": started,
                        "retry_exhausted": last,
                        "retry_delay_ms": 0 if last else round(delay.total_seconds() * 1000),
                    }
                    run.update(diagnostics)
                elif isinstance(error, ModelRequestError):
                    deadline = provider_deadline(job)
                    run = {**run, "provider_deadline": deadline}
                    left = deadline - job.update_time.timestamp()
                    last = left <= 0
                    if not last:
                        delay = min(delay, timedelta(seconds=left))
                run = {**run, "s4_attempt_limit": job.attempt + (1 if last else 2)}
                if not isinstance(error, StaleSnapshot):
                    diagnostics = {
                        "failure_phase": phase,
                        "error_type": type(error).__name__,
                        "reason": reason,
                        "retry_delay_ms": 0 if last else round(delay.total_seconds() * 1000),
                        "retry_exhausted": last,
                    }
                    run.update(diagnostics, error=type(error).__name__)
                if last:
                    detail = exhausted(job, reason, used)
            # Releasing the claim also needs a slot. Keep trying the fenced
            # release only, never the business write. A real DB error, stale
            # token or stop signal ends this wait immediately after checkout.
            until = time.monotonic() + self.lease.total_seconds() / 2
            while True:
                try:
                    with wait_for_capacity(max(0.001, until - time.monotonic())):
                        self.db.retry_job(
                            job, delay, detail, count_attempt=count_attempt, entry_run=run
                        )
                    break
                except Exception as exc:
                    if (
                        not is_pool_busy(exc)
                        or time.monotonic() >= until
                        or self._stopping.wait(0.05)
                    ):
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
        except Exception as e:
            logger.warning("Project Add job %s: recording the retry failed (%s)",
                           job.episode_id, type(e).__name__)  # fmt: skip
        else:
            if detail and not diagnostics:
                diagnostics = (
                    {"reason": detail["reason"]}
                    if detail.get("retry_exhausted")
                    else {"error_type": type(error).__name__}
                )
            timed_stage.emit_now(
                "project_add",
                stage_name(job.stage),
                event=(
                    "pool_wait"
                    if diagnostics.get("reason") == "POOL_BUSY"
                    else "job_deferred"
                    if not count_attempt
                    else "job_retry"
                ),
                episode_id=job.episode_id,
                attempt=job.attempt,
                **diagnostics,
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
