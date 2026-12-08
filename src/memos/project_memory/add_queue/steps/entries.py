"""S4 decisions and experiences: merge the Drafts of attached Episodes into their Topics.

S3 attached the Episode (and any staged Episodes its Formation moved) to Topics and stored the
plan in organize_result.topic_plan, with the summary and description S3 generated for each
Topic. S4 reloads the Topics' current entries (`refresh_topic_plan`), merges the Drafts with the
decision / experience models (`prepare_merge`), embeds the projection and the Topic header
(`index_changeset`) and commits it with `commit_changeset` in the stage transaction: the
entries, the summary and description, the receipt (the Topic ids make the derived outcome
committed; without them the Episode stays staged), and the receipts of the moved Episodes.

The commit goes through the writer's entry lanes: other Episodes committing to the same Topic
in the meantime (new timeline, experiences or decisions, its sources and anchors) are no
conflict, and topics.version is not checked. Only an experience or decision row this merge
replaces that changed since the read is a VersionConflictError: the stage fails and the job is
claimed again, which merges against the fresh rows (the third failure marks it failed). New
entries have stable ids, so the retry writes the same rows. organize_result.lanes records
which entry types were committed or skipped. A Topic deleted in the meantime ends the job
failed at once.
"""

from __future__ import annotations

from typing import Any

from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_attachment import refresh_topic_plan
from memos.project_memory.add_commit import EpisodeFenceError, commit_changeset
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import attach_metadata, prepare_merge

from .common import AddResult, AddStep
from .topics import commit_key


class EntryStep(AddStep):
    """Merge the decisions and experiences of the Episode into its topics.

    work: refresh the attached Topics, merge and embed; the target is DONE.
    write: commit_changeset with the entry writes and the receipts.
    """

    stage = AddStage.ORGANIZE_ENTRIES

    def work(self, job: AddJob) -> AddResult:
        episode = self.store.load_episode(job.episode_id)
        if episode is None:
            raise EpisodeFenceError("The Episode no longer exists")
        plan = episode["topic_plan"]
        if not plan:
            raise EpisodeFenceError("The Episode has no attached Topics")
        if any("metadata" not in assignment for assignment in plan["assignments"]):
            # A plan S3 stored before it generated the summary (an earlier release).
            plan = attach_metadata(self.ctx.hub, plan)
        plan = refresh_topic_plan(self.store, plan, embedder=self.ctx.embedder)
        changeset = index_changeset(
            prepare_merge(self.ctx.hub, plan),
            self.ctx.embedder,
            self.ctx.dim,
            model_id=self.ctx.embedding_model_id,
        )
        job.topic_ids = list(changeset["linked_topic_ids"])
        return AddResult(target=AddStage.DONE, data={"changeset": changeset})

    def write(self, cur: Any, tx: Any, job: AddJob, result: AddResult) -> None:
        receipt = commit_changeset(
            cur, job.episode_id, result.data["changeset"], key=commit_key(job)
        )
        job.topic_ids = list(receipt["topic_ids"])
