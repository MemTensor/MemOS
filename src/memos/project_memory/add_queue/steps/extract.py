"""S2 extract: to be implemented by the algorithm team."""

from __future__ import annotations

from typing import Any

from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_queue.base_step import BaseStep, StepResult


class ExtractStep(BaseStep):
    """Extract Drafts, the trajectory summary and the Turn vectors of the Episode.

    run: put the Drafts on job.drafts; the target is ORGANIZE_TOPICS (stage 3).
    save: db.update_episode(tx, ...) for the summary and its vector, and
    db.upsert_turns(tx, ...) for the Turns.
    """

    stage = AddStage.EXTRACT

    def run(self, job: AddJob) -> StepResult:
        raise NotImplementedError

    def save(self, tx: Any, job: AddJob, result: StepResult) -> None:
        raise NotImplementedError
