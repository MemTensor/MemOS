"""What the four Add steps share: their context, the hand-off result and the event log.

Each step implements `work(job)` (reads and model calls, no business writes) and
`write(cur, tx, job, result)` (business writes in the stage transaction). `AddStep` wraps them
into the `run` / `save` contract of `BaseStep`:

- run meters model usage and work time. For S4 the Worker appends failure events
  in the same transaction as the guarded retry or terminal state change.
- save runs `write` with a dictionary cursor on the stage transaction (`add_cursor`) inside a
  savepoint, then records claimed, finished (at DONE) and stage_done events;
- an error that no retry can fix (`TERMINAL_ERRORS`: the Space was cleared or removed, a Draft
  lost its source witness) ends the job at once: stage FAILED (6) with the error, instead of
  three identical failures. In save the business writes are rolled back to the savepoint
  first;
- `RetryLaterError` from work or write releases the lease instead of failing: the job is not
  claimable before next_retry_time, and it counts as an attempt only when the step says so
  (S3 lost its classification to a concurrent Formation: discard and re-claim, no attempt).
"""

from __future__ import annotations

import time

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import TYPE_CHECKING, Any

from memos.llms.usage import meter_usage
from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.item import AddOutcome, AddStage, JsonPart, add_outcome
from memos.project_memory.add_commit import DraftWitnessError, EpisodeFenceError
from memos.project_memory.add_index import ProjectionCache
from memos.project_memory.add_queue.base_step import BaseStep, StepResult
from memos.project_memory.add_store import add_cursor, json_value, record_event, stage_name


if TYPE_CHECKING:
    from collections.abc import Callable

    from memos.project_dbs.base import BaseProjectDB
    from memos.project_dbs.item import AddJob
    from memos.project_memory.add_attachments import AttachmentParser
    from memos.project_memory.add_store import PostgresAddStore
    from memos.project_memory.judge import ModelHub


logger = get_logger(__name__)

# The Worker marks a job failed at its third failure in one stage (MAX_JOB_ATTEMPTS).
LAST_ATTEMPT = 2
TERMINAL_ERRORS = (EpisodeFenceError, DraftWitnessError)
_ERROR_CODES = {"VERSION_CONFLICT": 40901, "SPACE_CLEARED": 40902, "INVALID_EVIDENCE": 42201}


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class RetryLaterError(Exception):
    """Release the claimed job and re-deliver it after `delay` (add_jobs.next_retry_time)."""

    def __init__(self, delay: timedelta, *, count_attempt: bool = True, reason: str = "") -> None:
        super().__init__(reason or "retry later")
        self.delay = delay
        self.count_attempt = count_attempt
        self.reason = reason


@dataclass(frozen=True)
class StepContext:
    """Collaborators and limits shared by the steps of one process."""

    store: PostgresAddStore
    hub: ModelHub | None
    embedder: Callable[[list[str]], list[list[float]]] | None = None
    embedding_model_id: str | None = None
    input_budget: int = 12_000
    clock: Callable[[], datetime] = _utcnow
    # Parses attachments still pending when S2 starts (add_attachments.ensure_attachments).
    attachments: AttachmentParser | None = None
    experience_extra_budget: int = 2_048
    projection_cache: ProjectionCache = field(
        default_factory=ProjectionCache, compare=False, repr=False
    )

    @property
    def dim(self) -> int:
        return self.store.dim


@dataclass
class AddResult(StepResult):
    """What work hands to write: the stage's data, its cost, and a terminal error if any."""

    data: dict[str, Any] = field(default_factory=dict)
    error: dict[str, Any] | None = None
    run_ms: int = 0
    usage: list[dict[str, Any]] = field(default_factory=list)


def organize_result(job: AddJob) -> dict[str, Any]:
    """The job's organize_result as a plain dict (a copy)."""
    return job.organize_result.model_dump(mode="json") if job.organize_result else {}


def set_organize_result(job: AddJob, data: dict[str, Any]) -> None:
    job.organize_result = JsonPart.model_validate(data)


def plan_episodes(plan: dict) -> list[dict]:
    """Include every copy of a draft, including the unfiled S4 plan."""
    if staged := plan.get("staging_episode"):
        return [staged]
    return [ep for a in plan.get("assignments") or [] for ep in a["episodes"]]


def last_attempt(job: AddJob) -> bool:
    """This run is the job's last try in its stage: a failure now marks it failed."""
    return job.attempt >= LAST_ATTEMPT


def stage_error(job: AddJob, reason: str, message: str) -> dict[str, Any]:
    """A PipelineError for add_jobs.error."""
    return {
        "code": _ERROR_CODES.get(reason, 50001),
        "reason": reason,
        "message": message,
        "origin": {"stage": stage_name(job.stage), "episode_id": job.episode_id},
    }


def _terminal_reason(error: Exception) -> str:
    return "INVALID_EVIDENCE" if isinstance(error, DraftWitnessError) else "SPACE_CLEARED"


class AddStep(BaseStep):
    """A stage of the Add pipeline over the shared project memory storage."""

    def __init__(self, db: BaseProjectDB, ctx: StepContext) -> None:
        super().__init__(db)
        self.ctx = ctx

    @property
    def store(self) -> PostgresAddStore:
        return self.ctx.store

    # ---------- for the steps ----------
    def work(self, job: AddJob) -> AddResult:
        """Read and call models; set the add_jobs fields on job. Writes nothing."""
        raise NotImplementedError

    def write(self, cur: Any, tx: Any, job: AddJob, result: AddResult) -> None:
        """Business writes of the stage; `cur` is a dictionary cursor on `tx`'s transaction."""

    # ---------- BaseStep ----------
    def run(self, job: AddJob) -> AddResult:
        started = time.perf_counter()
        with meter_usage() as meter:
            try:
                result = self.work(job)
            except TERMINAL_ERRORS as exc:
                result = self._terminal(job, exc)
            except Exception as exc:
                if job.stage == AddStage.ORGANIZE_ENTRIES:
                    exc.entry_run = {
                        "run_ms": round((time.perf_counter() - started) * 1000),
                        "usage": meter.summary(),
                        "error": type(exc).__name__,
                    }
                else:
                    self._record_failure(job, started, meter.summary(), exc)
                raise
        result.run_ms = round((time.perf_counter() - started) * 1000)
        result.usage = meter.summary()
        return result

    def save(self, tx: Any, job: AddJob, result: StepResult) -> None:
        assert isinstance(result, AddResult)
        with add_cursor(tx, self.store.schema_name) as cur:
            if result.error is None:
                cur.execute(sql.savepoint(sql.ADD_STEP))
                try:
                    self.write(cur, tx, job, result)
                except TERMINAL_ERRORS as exc:
                    cur.execute(sql.rollback_to(sql.ADD_STEP))
                    terminal = self._terminal(job, exc)
                    result.error, result.target = terminal.error, terminal.target
                else:
                    cur.execute(sql.release(sql.ADD_STEP))
            if result.error is not None:
                # advance_job cleared the error and set the target: end the job failed here.
                # failed_stage keeps the stage that failed for the claim gates of later
                # Episodes, which stage 6 on its own no longer says.
                cur.execute(
                    sql.FAIL_STEP,
                    (
                        int(AddStage.FAILED),
                        int(job.stage),
                        json_value(result.error),
                        job.episode_id,
                    ),
                )
            self._record_done(cur, job, result)

    # ---------- terminal errors and events ----------
    def _terminal(self, job: AddJob, error: Exception) -> AddResult:
        reason = _terminal_reason(error)
        logger.warning("Project Add job %s ends failed in stage %s (%s)", job.episode_id,
                       int(job.stage), reason)  # fmt: skip
        return AddResult(target=AddStage.DONE, error=stage_error(job, reason, str(error)))

    def _events(
        self,
        cur: Any,
        job: AddJob,
        *,
        next_stage: str,
        outcome: str | None,
        run_ms: int,
        usage: list[dict[str, Any]],
        error: str | None = None,
        reason: str | None = None,
        finished: bool = False,
    ) -> None:
        stage = stage_name(job.stage)
        token = job.lease_token
        record_event(
            cur,
            None,
            job.episode_id,
            "stage_done",
            stage=stage,
            attempt=job.attempt,
            detail={
                "label": stage,
                "token": token,
                "run_ms": run_ms,
                "next_stage": next_stage,
                "outcome": outcome,
                "reason": reason,
                "error": error,
                "applied": True,
                "usage": usage,
            },
        )
        if finished:
            record_event(cur, None, job.episode_id, "finished", stage=next_stage,
                         attempt=job.attempt,
                         detail={"outcome": outcome, "reason": reason})  # fmt: skip

    def _record_done(self, cur: Any, job: AddJob, result: AddResult) -> None:
        failed = result.error is not None
        done = result.target == AddStage.DONE or failed
        # What the job ends as: a failure is stage FAILED, a finished stage is judged from the
        # fields the step wrote (see add_outcome); an unfinished one is pending.
        end = AddStage.FAILED if failed else AddStage.DONE
        outcome = add_outcome(end, job.topic_ids, job.drafts) if done else AddOutcome.PENDING
        reason = (result.error or {}).get("reason") or result.data.get("retry_reason")
        next_stage = stage_name(end if done else result.target)
        result.log_fields = {
            "attempt": job.attempt,
            "run_ms": result.run_ms,
            "next_stage": next_stage,
            "outcome": outcome.value,
            "calls": sum(row["calls"] for row in result.usage),
            "total_tokens": sum(row["total_tokens"] for row in result.usage),
        }
        if reason:
            result.log_fields["reason"] = reason
        self._events(
            cur,
            job,
            next_stage=next_stage,
            outcome=outcome.value if done else None,
            run_ms=result.run_ms,
            usage=result.usage,
            reason=reason,
            finished=done,
        )

    def _record_failure(
        self, job: AddJob, started: float, usage: list[dict[str, Any]], error: Exception
    ) -> None:
        """A failed run in the event log, in a transaction of its own; best effort."""
        final = last_attempt(job)
        try:
            with self.store.transaction() as cur:
                if job.stage == AddStage.EXTRACT:
                    cur.execute(sql.lock_add_job(), (job.episode_id,))
                    cur.execute(sql.EXTRACT_HELD, (job.episode_id, job.lease_token))
                    if not cur.fetchone():
                        return
                self._events(
                    cur,
                    job,
                    next_stage=stage_name(AddStage.FAILED) if final else "retry_wait",
                    outcome=AddOutcome.FAILED.value if final else None,
                    run_ms=round((time.perf_counter() - started) * 1000),
                    usage=usage,
                    error=type(error).__name__,
                    finished=final,
                )
        except Exception as exc:
            logger.warning("Project Add could not record the failure of %s (%s)",
                           job.episode_id, type(exc).__name__)  # fmt: skip
