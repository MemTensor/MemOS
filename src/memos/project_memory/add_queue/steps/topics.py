"""S3 chooses existing Topics and persists the plan for S4, including unfiled drafts."""

from __future__ import annotations

import random

from datetime import timedelta
from typing import Any

from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_algorithm import organize_episode, recall_candidates
from memos.project_memory.add_attachment import attach_plan
from memos.project_memory.add_commit import EpisodeFenceError
from memos.project_memory.add_index import ranked_topics
from memos.project_memory.add_merge import VersionConflictError, attach_metadata
from memos.project_memory.judge import JEV_COOLDOWN_SECONDS, JevCircuitOpenError

from .common import AddResult, AddStep, RetryLaterError


def commit_key(job: AddJob) -> str:
    """The receipt key of a commit made under this claim."""
    return f"{job.episode_id}:{job.lease_token}"


class TopicStep(AddStep):
    """Persist assignment and overview; only S4 writes entries."""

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
        try:
            plan = organize_episode(
                self.ctx.hub,
                episode,
                recall_candidates(episode, topics, ranked, degraded=degraded),
                None,
                space,
                now=self.ctx.clock(),
            )
        except JevCircuitOpenError as exc:
            raise RetryLaterError(
                timedelta(seconds=JEV_COOLDOWN_SECONDS), count_attempt=False, reason=str(exc)
            ) from exc
        current_space = self.store.read_space(job.space_id)
        if current_space is None:
            raise EpisodeFenceError("The Space was removed")
        cleared = current_space.get("clear_time")
        if cleared is not None and cleared >= episode["accept_time"]:
            return AddResult(target=AddStage.DONE)
        if plan["assignments"]:
            plan = attach_metadata(self.ctx.hub, plan)
        return AddResult(target=AddStage.ORGANIZE_ENTRIES, data={"plan": plan})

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
