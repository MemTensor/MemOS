"""The project Add pipeline of one process: acceptance, the Add queue and the timer.

Acceptance (`add_acceptance`) stores the messages and opens or closes Episodes; closed
Episodes wait in `add_jobs` at stage 1 and the Add queue (`add_queue`, one Worker per stage)
claims and runs them stage by stage: S1 segment, S2 extract, S3 topics, S4 entries. The timer
closes due Episodes (`close_due_episodes`) and scans for Spaces whose completed staged
Episodes reach the count or time threshold. Committing a cold-start staged Episode also
wakes Formation for its Space between scans. `flush` closes a Space's open Episodes now,
and forces Formation on ready work without waiting for the entire Space (dev and eval).

The queue and the timer run only in processes with
PROJECT_MEMORY_ADD_WORKER on (the default). Quiet-Space Formation runs one at a time per Space
across processes under a session advisory lock.
"""

from __future__ import annotations

import os
import threading
import time

from collections import OrderedDict
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from memos.context.context import model_log_context
from memos.llms.usage import EMBEDDING, expect_usage
from memos.log import get_logger
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.pool import is_pool_busy, wait_for_capacity

from .add_acceptance import AddAcceptance
from .add_algorithm import (
    FORMATION_BATCH_SIZE,
    due_formation_batch,
    formation_threshold,
    organize_staged,
)
from .add_attachment import pending_formation_plans, pending_formation_spaces
from .add_attachments import AttachmentParser
from .add_commit import DraftWitnessError, EpisodeFenceError, commit_formation
from .add_merge import StaleSnapshot
from .add_queue import AddQueue, QueueSettings
from .add_queue.recovery import AddRecovery
from .add_queue.steps import EntryStep, ExtractStep, SegmentStep, StepContext, TopicStep
from .add_queue.steps.topics import recall_topic_snapshot
from .add_vectors import SourceVectors
from .config import s4_settings
from .entry_budget import guarded
from .entry_checkpoint import checkpoints
from .entry_conflicts import conflict_expired, emit, retry_reason, wait_events
from .entry_hot import acquire, queues
from .entry_publish import prepare_entries
from .entry_retry import failure_reason, request_outage
from .formation_run import (
    FormationPlanning,
    FormationRun,
    check_formation_session,
    formation_session,
)
from .judge import ModelError, ModelRequestError


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from memos.project_dbs.base import BaseProjectDB

    from .add_acceptance import AcceptedAdd
    from .add_attachments import FileParse, ImageParse
    from .add_store import PostgresAddStore
    from .judge import ModelHub

logger = get_logger(__name__)
_PLANNING_RETRIES = 3


def _formation_result(results: list[dict], *, isolated: bool = False) -> dict[str, Any]:
    """Keep the last batch's status and all committed receipts, even on partial failure."""
    if len(results) == 1:
        return results[0]
    completed = [r for r in results if r["ran"]]
    if not completed:
        return results[-1]
    # A retrying isolated member cannot hide successful siblings. A flush
    # over successive pages must still expose a failure on its final page.
    last = (
        completed[-1]
        if isolated
        else next((r for r in reversed(results) if not r.get("exhausted")), completed[-1])
    )
    return {
        **last,
        "staged": sum(r["staged"] for r in completed),
        "topic_ids": sorted({tid for r in completed for tid in r["topic_ids"]}),
        "created_topic_ids": sorted({tid for r in completed for tid in r["created_topic_ids"]}),
        "moved": {eid: tid for r in completed for eid, tid in r["moved"].items()},
        "rejected": [item for r in completed for item in r["rejected"]],
    }


@dataclass(frozen=True)
class RuntimeSettings:
    """PROJECT_MEMORY_<NAME> environment variables; the queue's are QueueSettings."""

    scan_seconds: int = 60
    formation_count: int = 5
    formation_interval: int = 1800
    input_budget: int = 12_000
    experience_extra_budget: int = 2_048

    @classmethod
    def from_env(cls) -> RuntimeSettings:
        return cls(
            **{
                name: type(default)(os.getenv(f"PROJECT_MEMORY_{name.upper()}", str(default)))
                for name, default in vars(cls()).items()
            }
        )

    def __post_init__(self) -> None:
        if min(vars(self).values()) <= 0:
            raise ValueError("Project memory runtime limits must be positive")


class EpisodeAddRuntime:
    def __init__(
        self,
        store: PostgresAddStore,
        hub: ModelHub,
        db: BaseProjectDB,
        settings: RuntimeSettings | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
        embedder: Callable[[list[str]], list[list[float]]] | None = None,
        embedding_model_id: str | None = None,
        queue_settings: QueueSettings | None = None,
        image_parser: ImageParse | None = None,
        file_parser: FileParse | None = None,
    ) -> None:
        self.store = store
        self.hub = hub
        self.db = db
        self.settings = settings or RuntimeSettings.from_env()
        self.now = clock or (lambda: datetime.now(timezone.utc))
        self.embedder = self._metered(embedder, embedding_model_id) if embedder else None
        self.embedding_model_id = embedding_model_id
        # Acceptance reads the database clock after locking the Spaces, so its
        # timestamps are ordered with clears even when the worker clock drifts.
        self.acceptance = AddAcceptance(store, db=db)
        # Project rows immediately. Project a Turn only once it is sealed.
        # The timer picks up expired Turns as well as retries.
        self.vectors = SourceVectors(store, db, self.embedder, hub=hub)
        # Images and files of accepted messages: parsed in the background after acceptance
        # and, for any still pending, at the start of S2; a parse rewrites its placeholder row.
        self.attachments = AttachmentParser(
            store, image=image_parser, file=file_parser, on_parsed=self.vectors.write
        )
        self.context = StepContext(
            store,
            hub,
            embedder=self.embedder,
            embedding_model_id=embedding_model_id,
            input_budget=self.settings.input_budget,
            experience_extra_budget=self.settings.experience_extra_budget,
            clock=lambda: self.now(),
            attachments=self.attachments,
            on_cold_staged=self._notify_formation,
        )
        self.steps = [
            SegmentStep(db, self.context),
            ExtractStep(db, self.context),
            TopicStep(db, self.context),
            EntryStep(db, self.context),
        ]
        self.queue = AddQueue(db, self.steps, queue_settings)
        self.recovery = AddRecovery(store, embedder=self.embedder, model_id=embedding_model_id)
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._formation_thread: threading.Thread | None = None
        self._formation_ready = threading.Condition()
        self._formation_pending: OrderedDict[str | None, None] = OrderedDict()
        self._formation_locks: dict[str, threading.Lock] = {}
        self._backoff: dict[str, float] = {}  # space -> monotonic time Formation may run again
        self._guard = threading.Lock()

    @staticmethod
    def _metered(
        embedder: Callable[[list[str]], list[list[float]]], model: str | None
    ) -> Callable[[list[str]], list[list[float]]]:
        """Count embedding calls of backends that do not report usage as usage-less."""

        def embed(texts: list[str]) -> list[list[float]]:
            with expect_usage(EMBEDDING, model):
                return embedder(texts)

        return embed

    # ---------- requests ----------
    @model_log_context(scene="add")
    def accept(self, request: Any) -> dict[str, Any]:
        """Accept an Add request. Project memory is always asynchronous: async_mode and mode are
        ignored and the task is reported running; get/status follows it."""
        messages = getattr(request, "messages", None) or []
        if (
            getattr(request, "memory_content", None) or getattr(request, "doc_path", None)
        ) and not any(isinstance(m, dict) and m.get("role") for m in messages):
            # memory_content / doc_path belong to personal memory; with no role messages there is
            # nothing for the project path to accept, so it stays out of the request's way.
            return {
                "success": True,
                "task_id": getattr(request, "task_id", None),
                "status": "completed",
            }
        accepted = self.acceptance.accept(request)
        with model_log_context(task_id=accepted.task_id):
            self._after_commit(accepted)
        return {
            "success": True,
            "task_id": accepted.task_id,
            "status": "running",
        }

    def _after_commit(self, accepted: AcceptedAdd) -> None:
        """Work that follows the committed acceptance and never fails the request: the rows'
        vectors and the vectors of the turns the request closed (the fast path, before the Add
        returns), then their pending attachments go to the background parser."""
        if accepted.rows:
            try:
                self.vectors.write(accepted.rows, previous_turn=accepted.previous_turn)
            except Exception as exc:
                logger.warning("Project row vectors stay pending (%s)", type(exc).__name__)
        pending = sorted(
            {
                row.message_id
                for row in accepted.rows
                if row.attachment is not None and row.attachment.status == "pending"
            }
        )
        try:
            self.attachments.submit(accepted.project_id, accepted.conversation_key, pending)
        except Exception as exc:
            logger.warning("Project attachments wait for S2 (%s)", type(exc).__name__)

    def status(self, task_id: str, user_id: str) -> dict[str, Any] | None:
        return self.acceptance.status(task_id, user_id)

    # ---------- background ----------
    def start(self) -> None:
        """Start the queue's Workers and the timer, unless
        PROJECT_MEMORY_ADD_WORKER is off in this process."""
        if not self.queue.settings.worker:
            logger.info("Project Add background work is off in this process")
            return
        if self._thread is not None:
            return
        self._stopped.clear()
        self._formation_thread = threading.Thread(
            target=self._formation_scan, name="project-add-formation", daemon=True
        )
        self._formation_thread.start()
        self.queue.start()
        self._thread = threading.Thread(
            target=self._run_timer, name="project-add-timer", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        with self._formation_ready:
            self._stopped.set()
            self._formation_pending.clear()
            self._formation_ready.notify_all()
        self.attachments.close()  # pending parses resume at S2
        self.queue.stop()  # waits for the jobs in hand
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None
        if self._formation_thread:
            self._formation_thread.join(timeout=5)
            self._formation_thread = None

    def _run_timer(self) -> None:
        # Every process with workers runs it: closing skips rows another process holds.
        while not self._stopped.is_set():
            try:
                self.acceptance.close_due()
                self._notify_formation()
                self.recovery.warn_if_blocked()
            except Exception as exc:
                logger.warning("Project Add timer will retry (%s)", type(exc).__name__)
            try:
                with model_log_context(scene="backfill"):
                    self.vectors.backfill()
            except Exception as exc:
                logger.warning("Project row vectors will retry (%s)", type(exc).__name__)
            self._stopped.wait(self.settings.scan_seconds)

    def _notify_formation(self, space_id: str | None = None) -> None:
        """Queue a Space after S4 or a periodic scan (None), coalescing pending requests."""
        with self._formation_ready:
            if self._formation_thread is None or self._stopped.is_set():
                return
            self._formation_pending[space_id] = None
            self._formation_ready.notify()

    def _formation_scan(self) -> None:
        # Process new S4 notifications between Spaces of an ongoing periodic scan.
        periodic: OrderedDict[str, None] = OrderedDict()
        # Retry a contended wakeup on this thread, without blocking unrelated
        # Spaces or consuming a model attempt. Values are (deadline, backoff).
        busy: dict[str, tuple[float, float]] = {}
        # A slow scan may outlive stop's join timeout. Only the current thread may dequeue.
        while self._formation_thread is threading.current_thread():
            with self._formation_ready:
                if self._stopped.is_set():
                    return
                timeout = None
                if busy:
                    first = min(busy, key=lambda key: busy[key][0])
                    timeout = busy[first][0] - time.monotonic()
                    if timeout <= 0:
                        self._formation_pending[first] = None
                pending = self._formation_pending or periodic
                if not pending:
                    self._formation_ready.wait(timeout)
                    continue
                # Remove before checking: an S4 arriving during the check queues a new pass.
                space_id, _ = pending.popitem(last=False)
                notified = pending is self._formation_pending and space_id is not None
                if space_id is None and periodic:
                    # During an ongoing scan a tick advances one Space, even under S4 load.
                    space_id, _ = periodic.popitem(last=False)
                    notified = space_id in self._formation_pending
                    self._formation_pending.pop(space_id, None)
            if space_id is not None:
                periodic.pop(space_id, None)
                _, delay = busy.pop(space_id, (0, 0))
                result = self._check_formation(space_id)
                if (notified or delay) and result and result.get("reason") == "FORMATION_RUNNING":
                    delay = min(2 * delay or 1, self.settings.scan_seconds)
                    busy[space_id] = (time.monotonic() + delay, delay)
            else:
                try:
                    periodic = self._formation_spaces()
                except Exception as exc:
                    logger.warning("Project Add Formation scan will retry (%s)", type(exc).__name__)

    def _check_formation(self, space_id: str) -> dict[str, Any] | None:
        try:
            return self.form_space(space_id)
        except Exception as exc:
            # Store trouble is usually transient: retry after a few scans.
            self._back_off(space_id, self.settings.scan_seconds * 5)
            logger.warning(
                "Project Add Formation for a quiet Space backs off (%s)", type(exc).__name__
            )
            return None

    # ---------- quiet-Space Formation ----------
    def _formation_spaces(self) -> OrderedDict[str, None]:
        # An interrupted Formation may have attached its last staged Episode already.
        try:
            with wait_for_capacity(s4_settings().pool_wait_seconds):
                pending_spaces = pending_formation_spaces(self.store)
                staged_spaces = self.store.staged_space_ids()
        except Exception as exc:
            if is_pool_busy(exc):
                return OrderedDict()
            raise
        return OrderedDict.fromkeys([*pending_spaces, *staged_spaces])

    def form_due_spaces(self) -> list[dict[str, Any]]:
        """Resume interrupted Formation and run batches due by count or elapsed time."""
        results = []
        for space_id in self._formation_spaces():
            if self._stopped.is_set():
                break
            result = self._check_formation(space_id)
            if result and result["ran"]:
                results.append(result)
        return results

    def _back_off(self, space_id: str, seconds: int | None = None) -> None:
        # A Formation that cannot commit would fail the same way on the next scan.
        with self._guard:
            self._backoff[space_id] = time.monotonic() + (
                seconds or self.settings.formation_interval
            )

    def _backing_off(self, space_id: str) -> bool:
        with self._guard:
            until = self._backoff.get(space_id)
            if until is not None and until <= time.monotonic():
                del self._backoff[space_id]
                until = None
            return until is not None

    def _formation_lock(self, space_id: str) -> threading.Lock:
        with self._guard:
            return self._formation_locks.setdefault(space_id, threading.Lock())

    @model_log_context(scene="formation")
    def form_space(self, space_id: str, *, force: bool = False) -> dict[str, Any]:
        """Resume pending work or organize staged Episodes. A flush covers all ready batches.

        A nonblocking session lock covers recovery and every page while Episode commits keep going;
        the commit rechecks the staged rows and lease. A forced run ignores back-off and
        the interval. Only an exhausted batch consumes an attempt during a flush.
        """
        outcome: dict[str, Any] = {"space_id": space_id, "ran": False}
        if not force and self._backing_off(space_id):
            return {**outcome, "reason": "BACKING_OFF"}
        planning = self._formation_lock(space_id)
        if not planning.acquire(blocking=False):
            return {**outcome, "reason": "FORMATION_RUNNING"}
        try:
            with formation_session(self.db.config, space_id) as acquired:
                if not acquired:
                    return {**outcome, "reason": "FORMATION_RUNNING"}
                with wait_for_capacity(s4_settings().pool_wait_seconds):
                    return self._form_locked(space_id, force=force)
        finally:
            planning.release()

    def _form_locked(self, space_id: str, *, force: bool) -> dict[str, Any]:
        outcome = {"space_id": space_id, "ran": False}
        results = []
        try:
            resumed = set()
            waiting = False
            for plan in pending_formation_plans(self.store, space_id):
                result = self._complete_formation(plan, force=force)
                results.append(result)
                # Discovery order need not match edit FIFO. A later plan may
                # be the very owner needed to unblock the current one.
                if result.get("reason") in {"HOT_QUEUE_WAIT", "OVERVIEW_QUEUE_WAIT", "POOL_BUSY"}:
                    waiting = True
                    continue
                if not result["ran"] and not result.get("exhausted"):
                    return _formation_result(results)
                resumed.update(u["episode_id"] for u in plan["staged_updates"])
            # Never plan a new batch over the pending assignments.
            if waiting:
                return _formation_result(results)
            if not force and any(r["ran"] for r in results):
                # Recovery used this pass. A new S4 wakeup may have been
                # the reason we resumed the older plan in the first place.
                self._notify_formation(space_id)
                return _formation_result(results)

            space = self.store.read_space(space_id)
            if space:
                for page in self._formation_batches(space, resumed, force=force):
                    if not page:
                        results.append({**outcome, "reason": "NOT_DUE"})
                        break
                    check_formation_session(space_id)
                    result = self._form_batch(space, page, force=force)
                    results.append(result)
                    if (
                        not force
                        and (result["ran"] or result.get("deferred"))
                        and len(page) == FORMATION_BATCH_SIZE
                        and space["staged_since_last_formation"]
                        > sum(ep["awaiting_formation"] for ep in page)
                    ):
                        # S4 wakeups for this Space coalesce. Yield the lock and
                        # recheck the next page without waiting for the timer.
                        self._notify_formation(space_id)
                    if not result["ran"]:
                        if result.get("exhausted"):
                            continue
                        break
        except StaleSnapshot:
            self._back_off(space_id, self.settings.scan_seconds * 5)
            results.append({**outcome, "reason": "FORMATION_CONFLICT"})
        except (EpisodeFenceError, DraftWitnessError):
            self._back_off(space_id)
            results.append({**outcome, "reason": "FORMATION_REJECTED"})
        except Exception as exc:
            if not is_pool_busy(exc):
                raise
            results.append({**outcome, "reason": "POOL_BUSY", "exhausted": False})
        return _formation_result(results) if results else {**outcome, "reason": "NO_STAGED"}

    def _formation_batches(
        self, space: dict, resumed: set[str], *, force: bool
    ) -> Iterator[list[dict]]:
        """No pages means no staged work. An empty page means the queue is not due."""
        space_id = space["id"]
        if not force:
            now = self.now()
            new = space["staged_since_last_formation"]
            recent = self.store.recent_episode_count(space_id, now) if new else 0
            early = 0 < new < formation_threshold(space, self.settings.formation_count, recent)
            if staged := self.store.read_staged(
                space_id, limit=FORMATION_BATCH_SIZE, background=True, prioritize_fresh=early
            ):
                yield due_formation_batch(
                    space,
                    staged,
                    now,
                    recent_episodes=recent,
                    formation_count=self.settings.formation_count,
                    formation_interval=self.settings.formation_interval,
                )
            return
        # Snapshot IDs once. Moving a page changes offsets, and unclustered
        # Episodes stay at the front. Never hold a transaction across model calls.
        ids = [eid for eid in self.store.staged_episode_ids(space_id) if eid not in resumed]
        for start in range(0, len(ids), FORMATION_BATCH_SIZE):
            page = ids[start : start + FORMATION_BATCH_SIZE]
            staged = self.store.read_staged(space_id, limit=len(page), episode_ids=page)
            if staged:
                yield staged

    def _form_batch(self, space: dict, staged: list[dict], *, force: bool) -> dict[str, Any]:
        space_id = space["id"]
        outcome = {"space_id": space_id, "ran": False}
        now = self.now()

        def prepare():
            candidates, titles, counts = recall_topic_snapshot(self.context, staged)
            return organize_staged(
                self.hub,
                staged,
                space,
                candidates=candidates,
                existing_titles=titles,
                topic_counts=counts,
                now=now,
                count_attempt=not force,
            )

        # Retry the same page under the Space lock. Each call gets a fresh
        # deadline and lease. Only the final outcome touches the staged queue.
        for attempt in range(_PLANNING_RETRIES + 1):
            intake = FormationPlanning(self.store, space_id, staged)
            if reason := intake.claim():
                return {**outcome, "reason": reason}
            retry_reason = None
            try:
                if intake.failures > _PLANNING_RETRIES:
                    raise ModelError("Formation planning budget exhausted")
                with model_log_context(episode_id=intake.owner, attempt=str(intake.failures)):
                    plan = guarded(prepare, lambda: None, 120)
                if plan["formation"] is None:
                    raise ModelError("Formation unavailable")
                if not plan["assignments"]:
                    result = self._complete_formation(plan, force=force, planning=intake)
                    if result.get("reason") == "POOL_BUSY":
                        retry_reason = "POOL_BUSY"
                    return result
                plan = intake.attach(plan)
                break
            except Exception as exc:
                if is_pool_busy(exc):
                    retry_reason = "POOL_BUSY"
                    return {**outcome, "reason": "POOL_BUSY", "exhausted": False}
                if isinstance(exc, DraftWitnessError):
                    reason = "FORMATION_REJECTED"
                elif isinstance(exc, ModelError | TimeoutError):
                    reason = "FORMATION_MODEL_UNAVAILABLE"
                else:
                    raise
                logger.warning(
                    "Formation planning failed attempt=%d reason=%s", attempt + 1, reason
                )
                if max(attempt, intake.failures) >= _PLANNING_RETRIES:
                    intake.defer(staged, reason)
                    return {**outcome, "reason": reason, "deferred": True}
                retry_reason = reason
            finally:
                intake.finish(retry_reason)
        return self._complete_formation(plan, force=force)

    def _complete_formation(
        self, plan: dict, *, force: bool = False, planning: FormationPlanning | None = None
    ) -> dict[str, Any]:
        check_formation_session(plan["space_id"])
        try:
            with wait_for_capacity(s4_settings().pool_wait_seconds):
                return self._run_formation(plan, force=force, planning=planning)
        except Exception as exc:
            if not is_pool_busy(exc):
                raise
            # No ownership was granted, or the database was still full at
            # release. A later scan rechecks the actual lease in storage.
            return {
                "space_id": plan["space_id"],
                "ran": False,
                "reason": "POOL_BUSY",
                "exhausted": False,
            }

    def _run_formation(
        self, plan: dict, *, force: bool, planning: FormationPlanning | None = None
    ) -> dict[str, Any]:
        outcome = {"space_id": plan["space_id"], "ran": False}
        ctx = replace(
            self.context, embedder=self.embedder, embedding_model_id=self.embedding_model_id
        )
        if not plan.get("attachment"):
            if planning is None:
                raise StaleSnapshot("Missing Formation planning claim")
            changeset = prepare_entries(ctx, plan)
            changeset["planning_owner"] = planning.owner
            changeset["planning_token"] = planning.token
            check_formation_session(plan["space_id"])
            committed = commit_formation(self.store, changeset)
        else:
            run = FormationRun(self.store, plan)
            plan, reason = run.claim(force)
            if run.split:
                return _formation_result(
                    [self._complete_formation(p, force=force) for p in run.split], isolated=True
                )
            if reason:
                return {**outcome, "reason": reason, "exhausted": run.state.get("failures", 0) >= 3}
            terminal = deferred_only = outage = False
            deferred = []
            phase = "prepare"
            run.state.pop("failure_phase", None)
            run.state.pop("error_type", None)
            try:
                if not acquire(
                    self.store,
                    run.space,
                    run.owner,
                    run.token,
                    run.hot,
                    plan=plan,
                    deferred=deferred,
                ):
                    run.release("HOT_QUEUE_WAIT", deferred=True)
                    return {**outcome, "reason": "FORMATION_RUNNING"}
                with (
                    model_log_context(episode_id=run.owner, attempt=str(run.state["failures"])),
                    checkpoints(run.state["records"], run.persist),
                ):
                    changeset = guarded(
                        lambda: prepare_entries(ctx, plan, run=run, deferred=deferred),
                        lambda: None,
                        120,
                    )
                changeset["formation_token"] = run.token
                changeset["hot_until"] = run.hot_until
                phase = "commit"
                check_formation_session(run.space)
                committed = commit_formation(self.store, changeset)
                emit(wait_events(changeset, changeset.get("deferred_failures", [])))
                if committed.get("remaining_plan"):
                    reason = retry_reason(committed, committed["entries_failed"])
                    outage = request_outage(committed["entries_failed"])
                    deferred_only = reason in {
                        "HOT_QUEUE_WAIT",
                        "OVERVIEW_QUEUE_WAIT",
                        "VERSION_CONFLICT",
                    }
                    if reason == "SNAPSHOT_CHANGED":
                        terminal = (
                            committed["snapshot_exhausted"] and not committed["entries_failed"]
                        )
                        deferred_only = not terminal
            except LeaseLostError:
                return {**outcome, "reason": "FORMATION_CONFLICT"}
            except StaleSnapshot:
                reason = "SNAPSHOT_CHANGED"
                started = run.state.setdefault(
                    "s4_started_at", plan.get("s4_started_at", run.claimed_at)
                )
                retries = run.state.get("snapshot_attempts", 0)
                run.state["snapshot_attempts"] = retries + 1
                terminal = conflict_expired(started, run.claimed_at, retries, s4_settings())
                deferred_only = not terminal
            except (EpisodeFenceError, DraftWitnessError):
                reason = "FORMATION_REJECTED"
                terminal = True
            except Exception as exc:
                if is_pool_busy(exc):
                    reason = "POOL_BUSY"
                    deferred_only = True
                else:
                    reason = failure_reason(exc)
                    outage = isinstance(exc, ModelRequestError)
                    run.state.update(failure_phase=phase, error_type=type(exc).__name__)
            finally:
                queues.release(run.space, run.token)
            if reason:
                try:
                    run.release(reason, terminal=terminal, deferred=deferred_only, outage=outage)
                except LeaseLostError:
                    # Only the current owner may record a retry or a failure.
                    return {**outcome, "reason": "FORMATION_CONFLICT"}
                if not deferred_only and not outage:
                    logger.warning(
                        "Formation failed reason=%s attempt=%d episode_id=%s space_id=%s phase=%s error_type=%s",
                        reason,
                        run.state["failures"],
                        run.owner,
                        run.space,
                        phase,
                        run.state.get("error_type"),
                    )
                return {**outcome, "reason": reason, "exhausted": run.state["failures"] >= 3}
        return {
            **outcome,
            "ran": True,
            **committed,
            "staged": len(plan["staged_updates"]),
            "rejected": plan["formation"].get("rejected", []),
        }

    def flush(
        self, space_id: str, conversation_id: str | None = None, *, wait_seconds: float = 0.0
    ) -> dict[str, Any]:
        """Close selected Episodes and force Formation on ready work across the Space.

        Only wait while nothing is ready. In-flight Episodes remain owned by the Add
        workers and can be picked up by a later flush once staged.
        """
        closed = self.acceptance.close_open(space_id, conversation_id)
        try:
            self.vectors.flushed(closed)
        except Exception as exc:
            logger.warning("Flushed Turn vectors stay pending (%s)", type(exc).__name__)
        deadline = time.monotonic() + wait_seconds
        while True:
            pending = self.store.unfinished_episode_ids(space_id)
            formation = self.form_space(space_id, force=True)
            if not pending or formation.get("reason") != "NO_STAGED":
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                formation["reason"] = "EPISODES_IN_FLIGHT"
                break
            time.sleep(min(0.1, remaining))
        return {
            "space_id": space_id,
            "closed_episode_ids": closed,
            "pending_episode_ids": pending,
            "formation": formation,
            "staged_remaining": self.store.staged_count(space_id),
        }
