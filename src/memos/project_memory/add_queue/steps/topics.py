"""S3 topics: decide the Topics an Episode advances, or stage it in the Default Topic.

Recall reads every Topic of the Space (text, vector, anchors, the previous Episode's Topic, the
conversation); the previous Episode is no basis when S1 found the member switched work.
`organize_episode` asks the assignment model and, when enough Episodes are staged or the
interval passed, runs Formation inline with this Episode as its carrier.

- Assigned (the plan has assignments, this Episode's or Formation's): each assigned Topic's
  summary and description are generated here (`attach_metadata`) and kept in the plan; the
  Topic ownership and new Topics are written by `attach_plan` in the stage transaction and the
  job goes to ORGANIZE_ENTRIES (stage 4) with the plan in organize_result.topic_plan. S4
  commits the summary and description with the entries.
- Staged: the plan is committed at once (`commit_changeset`: the staging receipt, other
  staged Episodes' Formation updates) and the job ends DONE with its drafts (staged).
"""

from __future__ import annotations

import random

from copy import deepcopy
from datetime import timedelta
from typing import Any

from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_algorithm import organize_episode, recall_candidates
from memos.project_memory.add_attachment import attach_plan
from memos.project_memory.add_commit import EpisodeFenceError, commit_changeset
from memos.project_memory.add_index import index_changeset, ranked_topics
from memos.project_memory.add_merge import (
    VersionConflictError,
    attach_metadata,
    default_topic_id,
    default_topic_snapshot,
    prepare_merge,
)

from .common import AddResult, AddStep, RetryLaterError


def commit_key(job: AddJob) -> str:
    """The receipt key of a commit made under this claim."""
    return f"{job.episode_id}:{job.lease_token}"


class TopicStep(AddStep):
    """Decide the topics of the Episode, update them and attach the timeline.

    work: recall and organize; the target is ORGANIZE_ENTRIES (stage 4) with the plan, or DONE
    with the prepared staging change set.
    write: attach_plan, or commit_changeset for a staged Episode.
    """

    stage = AddStage.ORGANIZE_TOPICS

    def work(self, job: AddJob) -> AddResult:
        episode = self.store.load_episode(job.episode_id)
        if episode is None:
            raise EpisodeFenceError("The Episode no longer exists")
        if episode["topic_plan"]:
            # Attached already (a job left by the previous runtime): go on to the entries.
            return AddResult(target=AddStage.ORGANIZE_ENTRIES)
        space = self.store.read_space(job.space_id)
        if space is None:
            raise EpisodeFenceError("The Space was removed")
        topics = self.store.read_topics(job.space_id)
        boundary = episode.get("boundary") or {}
        if boundary and not boundary.get("continues_previous"):
            # The member moved to other work: the previous Topic is no must-consider candidate
            # and no previous-Episode basis for attaching.
            episode = {**episode, "previous": None}
        ranked, degraded = ranked_topics(self.store, episode, self.ctx.embedder)
        plan = organize_episode(
            self.ctx.hub,
            episode,
            recall_candidates(episode, topics, ranked, degraded=degraded),
            self.store.read_staged(job.space_id),
            space,
            now=self.ctx.clock(),
            formation_count=self.ctx.formation_count,
            formation_interval=self.ctx.formation_interval,
            all_topics=topics,
        )
        if plan["assignments"]:
            # A Space cleared while the plan was made settles the Episode without publishing.
            current_space = self.store.read_space(job.space_id)
            if current_space is None:
                raise EpisodeFenceError("The Space was removed")
            cleared = current_space.get("clear_time")
            if cleared is not None and cleared >= episode["accept_time"]:
                return AddResult(target=AddStage.DONE)
            plan = attach_metadata(self.ctx.hub, plan)
            return AddResult(target=AddStage.ORGANIZE_ENTRIES, data={"plan": plan})
        # A staged Episode has no Topic yet. Its Drafts are merged into the Space's Default
        # Topic so they are written to project_entries and can be recalled before Formation.
        existing = next(
            (topic for topic in topics if topic["id"] == default_topic_id(job.space_id)), None
        )
        plan["staging_episode"] = episode
        plan["default_topic"] = (
            {**deepcopy(existing), "default_topic": True}
            if existing is not None
            else default_topic_snapshot(job.space_id)
        )
        changeset = index_changeset(
            prepare_merge(self.ctx.hub, plan),
            self.ctx.embedder,
            self.ctx.dim,
            model_id=self.ctx.embedding_model_id,
        )
        return AddResult(target=AddStage.DONE, data={"changeset": changeset})

    def write(self, cur: Any, tx: Any, job: AddJob, result: AddResult) -> None:
        if plan := result.data.get("plan"):
            try:
                attach_plan(cur, plan, carrier_id=job.episode_id)
            except VersionConflictError as exc:
                # A Formation moved the Space while the plan was made: discard it and
                # organize the Episode again from what is now stored (no attempt spent).
                raise RetryLaterError(
                    timedelta(seconds=random.uniform(1, 5)),
                    count_attempt=False,
                    reason=str(exc),
                ) from exc
        elif changeset := result.data.get("changeset"):
            try:
                receipt = commit_changeset(cur, job.episode_id, changeset, key=commit_key(job))
            except VersionConflictError as exc:
                if not changeset.get("formation"):
                    raise
                # A concurrent Formation moved the Space on: this plan's staging base is
                # stale. Discard it and re-claim after the Formation settles; the Episode
                # loses no attempt because nothing about its own work was wrong.
                raise RetryLaterError(
                    timedelta(seconds=random.uniform(1, 5)),
                    count_attempt=False,
                    reason=str(exc),
                ) from exc
            job.topic_ids = list(receipt["topic_ids"])
