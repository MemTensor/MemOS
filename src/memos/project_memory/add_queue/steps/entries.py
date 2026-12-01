"""S4 decisions and experiences: to be implemented by the algorithm team."""

from __future__ import annotations

from typing import Any

from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_queue.base_step import BaseStep, StepResult


class EntryStep(BaseStep):
    """Merge the decisions and experiences of the Episode into its topics.

    run: read the topics (get_topics_detail) and similar entries (search_entries_by_*);
    the target is DONE.
    save: db.apply_changes(tx, change_set) with the entry writes.
    """

    stage = AddStage.ORGANIZE_ENTRIES

    def run(self, job: AddJob) -> StepResult:
        raise NotImplementedError

    def save(self, tx: Any, job: AddJob, result: StepResult) -> None:
        raise NotImplementedError
