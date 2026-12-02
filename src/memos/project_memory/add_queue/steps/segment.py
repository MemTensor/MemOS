"""S1 segment: to be implemented by the algorithm team."""

from __future__ import annotations

from typing import Any

from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_queue.base_step import BaseStep, StepResult


class SegmentStep(BaseStep):
    """Judge every turn of the Episode with JEV and decide whether to split it.

    run: set job.outcome etc. as needed; the target is EXTRACT (stage 2).
    save: when the Episode is split, call db.split_episode(tx, current_episode, new_episodes,
    new_jobs); the new Episodes start at stage 2. Otherwise nothing to write.
    """

    stage = AddStage.SEGMENT

    def run(self, job: AddJob) -> StepResult:
        raise NotImplementedError

    def save(self, tx: Any, job: AddJob, result: StepResult) -> None:
        raise NotImplementedError
