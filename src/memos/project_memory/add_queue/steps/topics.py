"""S3 topics: to be ported from the old runtime in a following commit."""

from __future__ import annotations

from memos.project_dbs.item import AddJob, AddStage

from .common import AddResult, AddStep


class TopicStep(AddStep):
    """Decide the topics of the Episode, update them and attach the timeline.

    run: recall candidates (search_topics_by_*, get_topics_detail, get_space), set
    job.topic_ids, job.organize_result and job.outcome; the target is ORGANIZE_ENTRIES
    (stage 4), or DONE with outcome SKIPPED when there is nothing to file.
    save: db.apply_changes(tx, change_set) with the topic creates and updates.
    """

    stage = AddStage.ORGANIZE_TOPICS

    def work(self, job: AddJob) -> AddResult:
        raise NotImplementedError
