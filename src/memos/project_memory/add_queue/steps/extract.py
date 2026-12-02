"""S2 extract: to be ported from the old runtime in the following commit."""

from __future__ import annotations

from memos.project_dbs.item import AddJob, AddStage

from .common import AddResult, AddStep


class ExtractStep(AddStep):
    """Extract Drafts, the trajectory summary and the Turn vectors of the Episode.

    run: put the Drafts on job.drafts; the target is ORGANIZE_TOPICS (stage 3).
    save: db.update_episode(tx, ...) for the summary and its vector, and
    db.upsert_turns(tx, ...) for the Turns.
    """

    stage = AddStage.EXTRACT

    def work(self, job: AddJob) -> AddResult:
        raise NotImplementedError
