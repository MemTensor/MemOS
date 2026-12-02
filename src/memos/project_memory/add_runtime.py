"""The project Add pipeline of one process: acceptance, the Add queue and the timer.

Acceptance (`add_acceptance`) stores the messages and opens or closes Episodes; closed
Episodes wait in `add_jobs` at stage 1 and the Add queue (`add_queue`, one Worker per stage)
claims and runs them stage by stage: S1 segment, S2 extract, S3 topics, S4 entries. The timer
closes due Episodes (`close_due_episodes`) and runs Formation for quiet Spaces whose staged
Episodes waited past the interval; `flush` closes a Space's open Episodes now, waits for
in-flight stages and forces Formation (dev and eval).

The queue, the timer and the metadata worker run only in processes with
PROJECT_MEMORY_ADD_WORKER on (the default). Quiet-Space Formation runs one at a time per Space
in this process; Formations in other processes are fenced by the Space's formation_version at
commit.
"""

from __future__ import annotations

import os
import threading
import time

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from memos.llms.usage import EMBEDDING, expect_usage
from memos.log import get_logger

from .add_acceptance import AddAcceptance
from .add_algorithm import formation_due, organize_staged
from .add_attachment import attach_formation, pending_formation_plans, refresh_attached_plan
from .add_attachments import AttachmentParser
from .add_chunks import SourceChunks
from .add_commit import DraftWitnessError, EpisodeFenceError, commit_formation
from .add_index import index_changeset
from .add_merge import VersionConflictError, prepare_merge
from .add_metadata import MetadataWorker
from .add_queue import AddQueue, QueueSettings
from .add_queue.steps import EntryStep, ExtractStep, SegmentStep, StepContext, TopicStep


if TYPE_CHECKING:
    from collections.abc import Callable

    from memos.project_dbs.base import BaseProjectDB

    from .add_acceptance import AcceptedAdd
    from .add_attachments import FileParse, ImageParse
    from .add_store import PostgresAddStore
    from .judge import ModelHub

logger = get_logger(__name__)


@dataclass(frozen=True)
class RuntimeSettings:
    """PROJECT_MEMORY_<NAME> environment variables; the queue's are QueueSettings."""

    sync_wait_seconds: float = 30.0
    scan_seconds: int = 60
    formation_count: int = 10
    formation_interval: int = 7200
    input_budget: int = 12_000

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
        legacy_status: Callable[[str, str], dict | None] | None = None,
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
        self.metadata = MetadataWorker(store, hub, self.embedder, embedding_model_id)
        self.legacy_status = legacy_status
        self.embedding_model_id = embedding_model_id
        self.acceptance = AddAcceptance(store, clock=self.now, db=db)
        # Source chunks and their vectors: written right after acceptance; the timer embeds
        # what is still pending.
        self.chunks = SourceChunks(store, db, self.embedder)
        # Images and files of accepted messages: parsed in the background after acceptance
        # and, for any still pending, at the start of S2; their text is chunked when parsed.
        self.attachments = AttachmentParser(
            store, image=image_parser, file=file_parser, on_parsed=self.chunks.write_attachments
        )
        self.context = StepContext(
            store,
            hub,
            embedder=self.embedder,
            embedding_model_id=embedding_model_id,
            input_budget=self.settings.input_budget,
            formation_count=self.settings.formation_count,
            formation_interval=self.settings.formation_interval,
            clock=lambda: self.now(),
            wake_metadata=self.metadata.wake,
            attachments=self.attachments,
        )
        self.steps = [
            SegmentStep(db, self.context),
            ExtractStep(db, self.context),
            TopicStep(db, self.context),
            EntryStep(db, self.context),
        ]
        self.queue = AddQueue(db, self.steps, queue_settings)
        self._stopped = threading.Event()
        self._thread: threading.Thread | None = None
        self._formation_thread: threading.Thread | None = None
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
    def accept(self, request: Any) -> dict[str, Any]:
        accepted = self.acceptance.accept(request)
        self._after_commit(accepted)
        status = "running"
        error = None
        if getattr(request, "async_mode", "async") == "sync":
            deadline = time.monotonic() + self.settings.sync_wait_seconds
            while True:
                current = self.status(accepted.task_id, request.user_id) or {}
                state = current.get("status", "completed")
                if state != "in_progress":
                    status = "failed" if state == "failed" else "completed"
                    error = (current.get("memory_views") or {}).get("project", {}).get("error")
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                time.sleep(min(0.1, remaining))

        result = {
            "success": status != "failed",
            "task_id": accepted.task_id,
            "status": status,
            "_duplicate": accepted.duplicate,
        }
        if error:
            result["error"] = error
        return result

    def _after_commit(self, accepted: AcceptedAdd) -> None:
        """Work that follows the committed acceptance and never fails the request: the new
        messages' chunks and vectors (the fast path, before the Add returns), then their
        pending attachments go to the background parser."""
        if accepted.new_messages:
            try:
                self.chunks.write_request(
                    accepted.project_id, accepted.conversation_key, accepted.new_messages
                )
            except Exception as exc:
                logger.warning("Project source chunks were not written (%s)", type(exc).__name__)
        pending = [
            message["message_id"]
            for message in accepted.new_messages
            if any(item.get("status") == "pending" for item in message.get("attachments") or [])
        ]
        try:
            self.attachments.submit(accepted.project_id, accepted.conversation_key, pending)
        except Exception as exc:
            logger.warning("Project attachments wait for S2 (%s)", type(exc).__name__)

    def status(self, task_id: str, user_id: str) -> dict[str, Any] | None:
        current = self.acceptance.status(task_id, user_id)
        old = self.legacy_status(task_id, user_id) if self.legacy_status else None
        if current is None:
            return old
        if old:
            views = current["memory_views"]
            project = views["project"]
            historical = old["memory_views"]["project"]["memory_ids"]
            project["memory_ids"] = sorted(set(project["memory_ids"]).union(historical))
            views["updated"] = len(project["memory_ids"])
        return current

    # ---------- background ----------
    def start(self) -> None:
        """Start the queue's Workers, the timer and the metadata worker, unless
        PROJECT_MEMORY_ADD_WORKER is off in this process."""
        if not self.queue.settings.worker:
            logger.info("Project Add background work is off in this process")
            return
        if self._thread is not None:
            return
        self._stopped.clear()
        self.metadata.start()
        self.queue.start()
        self._thread = threading.Thread(
            target=self._run_timer, name="project-add-timer", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        self.attachments.close()  # pending parses resume at S2
        self.queue.stop()  # waits for the jobs in hand
        if self._thread:
            self._thread.join(timeout=5)
            self._thread = None
        if self._formation_thread:
            self._formation_thread.join(timeout=5)
            self._formation_thread = None
        self.metadata.stop()

    def _run_timer(self) -> None:
        # Every process with workers runs it: closing skips rows another process holds.
        while not self._stopped.is_set():
            try:
                self.acceptance.close_due()
                self._start_formation_scan()
            except Exception as exc:
                logger.warning("Project Add timer will retry (%s)", type(exc).__name__)
            try:
                self.chunks.backfill()
            except Exception as exc:
                logger.warning("Project chunk vectors will retry (%s)", type(exc).__name__)
            self._stopped.wait(self.settings.scan_seconds)

    def _start_formation_scan(self) -> None:
        """Run quiet-Space Formation beside the timer so closing never waits on it."""
        if self._formation_thread is not None and self._formation_thread.is_alive():
            return
        self._formation_thread = threading.Thread(
            target=self._formation_scan, name="project-add-formation", daemon=True
        )
        self._formation_thread.start()

    def _formation_scan(self) -> None:
        try:
            self.form_due_spaces()
        except Exception as exc:
            logger.warning("Project Add Formation scan will retry (%s)", type(exc).__name__)

    # ---------- quiet-Space Formation ----------
    def form_due_spaces(self) -> list[dict[str, Any]]:
        """Run Formation for quiet Spaces whose staged Episodes waited past the interval."""
        results = []
        # An interrupted Formation may have attached its last staged Episode already.
        pending_spaces = [plan["space_id"] for plan in pending_formation_plans(self.store)]
        for space_id in dict.fromkeys([*pending_spaces, *self.store.staged_space_ids()]):
            if self._stopped.is_set():
                break
            try:
                result = self.form_space(space_id)
            except Exception as exc:
                # Store trouble is usually transient: retry after a few scans.
                self._back_off(space_id, self.settings.scan_seconds * 5)
                logger.warning(
                    "Project Add Formation for a quiet Space backs off (%s)", type(exc).__name__
                )
                continue
            if result["ran"]:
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

    def form_space(self, space_id: str, *, force: bool = False) -> dict[str, Any]:
        """Run one Formation over a Space's staged Episodes without a new Episode to carry it.

        Planning holds this process's lock of the Space only, so Episode commits keep going;
        the commit locks the Space row and rechecks every version it relies on. A forced run
        (flush) ignores back-off and the interval, and does not age staged Episodes.
        """
        outcome: dict[str, Any] = {"space_id": space_id, "ran": False}
        if not force and self._backing_off(space_id):
            return {**outcome, "reason": "BACKING_OFF"}
        planning = self._formation_lock(space_id)
        if not planning.acquire(blocking=False):
            return {**outcome, "reason": "FORMATION_RUNNING"}
        try:
            pending = pending_formation_plans(self.store, space_id)
            if pending:
                for plan in pending:
                    result = self._complete_formation(plan)
                    if not result["ran"]:
                        break
                return result
            space = self.store.read_space(space_id)
            staged = self.store.read_staged(space_id) if space else []
            if not staged:
                return {**outcome, "reason": "NO_STAGED"}
            now = self.now()
            if not force and not formation_due(
                space,
                staged,
                now,
                formation_count=self.settings.formation_count,
                formation_interval=self.settings.formation_interval,
            ):
                return {**outcome, "reason": "NOT_DUE"}
            plan = organize_staged(
                self.hub,
                staged,
                space,
                self.store.read_topics(space_id),
                now=now,
                count_attempt=not force,
            )
            if plan["formation"] is None:
                self._back_off(space_id)
                return {**outcome, "reason": "FORMATION_MODEL_UNAVAILABLE"}
            if plan["assignments"]:
                plan = attach_formation(self.store, plan)
            return self._complete_formation(plan)
        except VersionConflictError:
            self._back_off(space_id, self.settings.scan_seconds * 5)
            return {**outcome, "reason": "FORMATION_CONFLICT"}
        except (EpisodeFenceError, DraftWitnessError):
            self._back_off(space_id)
            return {**outcome, "reason": "FORMATION_REJECTED"}
        finally:
            planning.release()

    def _complete_formation(self, plan: dict) -> dict[str, Any]:
        """Commit a Formation's Entries, resuming persisted assignments after a restart."""
        outcome = {"space_id": plan["space_id"], "ran": False}
        if plan.get("attachment"):
            self.metadata.wake()
        for _ in range(3):
            if plan.get("attachment"):
                plan = refresh_attached_plan(self.store, plan)
            changeset = index_changeset(
                prepare_merge(self.hub, plan),
                self.embedder,
                self.store.dim,
                model_id=self.embedding_model_id,
            )
            try:
                committed = commit_formation(self.store, changeset)
            except VersionConflictError:
                if not plan.get("attachment"):
                    raise
            else:
                return {
                    **outcome,
                    "ran": True,
                    **committed,
                    "staged": len(plan["staged_updates"]),
                    "rejected": plan["formation"].get("rejected", []),
                }
        raise VersionConflictError("Repeated concurrent Formation changes")

    def flush(
        self, space_id: str, conversation_id: str | None = None, *, wait_seconds: float = 0.0
    ) -> dict[str, Any]:
        """Close open Episodes, wait for in-flight stages, then force Formation (dev and eval).

        Episodes still in flight after ``wait_seconds`` are reported and Formation waits for them;
        call again once they finish. Formation covers the whole Space's staged Episodes.
        """
        closed = self.acceptance.close_open(space_id, conversation_id)
        deadline = time.monotonic() + wait_seconds
        while (pending := self.store.unfinished_episode_ids(space_id)) and (
            time.monotonic() < deadline
        ):
            time.sleep(0.1)
        if pending:
            formation = {"space_id": space_id, "ran": False, "reason": "EPISODES_IN_FLIGHT"}
        else:
            formation = self.form_space(space_id, force=True)
        return {
            "space_id": space_id,
            "closed_episode_ids": closed,
            "pending_episode_ids": pending,
            "formation": formation,
            "staged_remaining": self.store.staged_count(space_id),
        }
