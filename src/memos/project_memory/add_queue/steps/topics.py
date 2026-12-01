"""S3 topics: to be implemented by the algorithm team."""

from __future__ import annotations

from typing import Any

from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_queue.base_step import BaseStep, StepResult


class TopicStep(BaseStep):
    """Decide the topics of the Episode, update them and attach the timeline.

    run: recall candidates (search_topics_by_*, get_topics_detail, get_space), set
    job.topic_ids, job.organize_result and job.outcome; the target is ORGANIZE_ENTRIES
    (stage 4), or DONE with outcome SKIPPED when there is nothing to file.
    save: db.apply_changes(tx, change_set) with the topic creates and updates.
    """

    stage = AddStage.ORGANIZE_TOPICS

    def run(self, job: AddJob) -> StepResult:
        raise NotImplementedError

    def save(self, tx: Any, job: AddJob, result: StepResult) -> None:
        raise NotImplementedError
