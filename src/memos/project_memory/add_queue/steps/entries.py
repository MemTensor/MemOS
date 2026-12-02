"""S4 decisions and experiences: to be ported from the old runtime in a following commit."""

from __future__ import annotations

from memos.project_dbs.item import AddJob, AddStage

from .common import AddResult, AddStep


class EntryStep(AddStep):
    """Merge the decisions and experiences of the Episode into its topics.

    run: read the topics (get_topics_detail) and similar entries (search_entries_by_*);
    the target is DONE.
    save: db.apply_changes(tx, change_set) with the entry writes.
    """

    stage = AddStage.ORGANIZE_ENTRIES

    def work(self, job: AddJob) -> AddResult:
        raise NotImplementedError
