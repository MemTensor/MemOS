"""The Add queue of one process: one Worker per stage 1-4."""

from __future__ import annotations

from datetime import timedelta
from typing import TYPE_CHECKING

from memos.log import get_logger
from memos.project_dbs.item import AddStage

from .settings import QueueSettings
from .worker import Worker


if TYPE_CHECKING:
    from memos.project_dbs.base import BaseProjectDB

    from .base_step import BaseStep


logger = get_logger(__name__)

STAGES = [AddStage.SEGMENT, AddStage.EXTRACT, AddStage.ORGANIZE_TOPICS, AddStage.ORGANIZE_ENTRIES]


class AddQueue:
    def __init__(
        self, db: BaseProjectDB, steps: list[BaseStep], settings: QueueSettings | None = None
    ) -> None:
        """
        Args:
            db: Storage of the jobs and business tables.
            steps: One step per stage 1-4.
            settings: Defaults to QueueSettings.from_env().
        """
        if sorted(step.stage for step in steps) != STAGES:
            raise ValueError(f"One step per stage 1-4 is required, got {[s.stage for s in steps]}")
        self.settings = settings or QueueSettings.from_env()
        lease = timedelta(seconds=self.settings.lease_seconds)
        self.workers = [
            Worker(db, step, self.settings.threads(step.stage), lease, self.settings)
            for step in sorted(steps, key=lambda s: s.stage)
        ]

    def start(self) -> None:
        """Start the workers, unless PROJECT_MEMORY_ADD_WORKER=false."""
        if not self.settings.worker:
            logger.info("Project Add workers are off in this process")
            return
        for worker in self.workers:
            worker.start()

    def stop(self) -> None:
        """Stop every worker; returns once their current jobs are done."""
        for worker in self.workers:
            worker.stop()
