"""Steps of the Add queue: one per stage (1-4), run by the Worker of that stage.

A Worker claims a job of its stage, calls run(job), then in one write transaction advances
the job and calls save(tx, job, result). Rules for a step:

- run reads and calls models. S2 and S4 can persist lease-fenced coordination and checkpoints.
- Fields that go to add_jobs (user_id, task_ids, drafts, organize_result, topic_ids) are set
  on the given job itself; episode_id, stage and lease_token stay as claimed. The outcome is
  not stored: it is derived from the stage, drafts and topic_ids (item.add_outcome).
- One instance serves every thread of its stage: keep no per-job state on self.
- run may run again for the same job (expired lease, crash, failure), so model calls may
  repeat; business rows are written only in save, together with the advance.
- save writes with tx (the storage methods taking cur) and lets errors propagate, so the
  whole stage rolls back.
- Any exception from run or save is a failure of the stage; the third one marks the job
  failed.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:
    from memos.project_dbs.base import BaseProjectDB
    from memos.project_dbs.item import AddJob, AddStage


@dataclass
class StepResult:
    """What run hands to save; steps subclass it to carry their business data."""

    target: AddStage  # stage to advance to, above job.stage
    # Fields of the stage_done log: save fills them, the Worker logs them once committed.
    log_fields: dict[str, Any] = field(default_factory=dict)
    # ... to be supplemented


class BaseStep(ABC):
    stage: AddStage  # the stage this step runs, set by each subclass

    def __init__(self, db: BaseProjectDB) -> None:
        self.db = db

    @abstractmethod
    def run(self, job: AddJob) -> StepResult:
        """Do the work of the stage without writing.

        Args:
            job: The claimed job; set the add_jobs fields to write on it.

        Returns:
            The target stage and the data for save.
        """

    @abstractmethod
    def save(self, tx: Any, job: AddJob, result: StepResult) -> None:
        """Write the business tables of the stage with tx; return at once if there are none.

        Args:
            tx: Cursor of the write transaction, already holding the advanced job.
            job: The job as run left it.
            result: What run returned.
        """
