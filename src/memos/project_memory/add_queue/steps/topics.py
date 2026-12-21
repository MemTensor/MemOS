"""S3 chooses existing Topics and persists the plan for S4, including unfiled drafts."""

from __future__ import annotations

import random

from datetime import timedelta
from functools import partial
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_algorithm import organize_episode, recall_candidates
from memos.project_memory.add_attachment import attach_plan
from memos.project_memory.add_commit import EpisodeFenceError
from memos.project_memory.add_index import ranked_topics, summary_key
from memos.project_memory.add_merge import VersionConflictError, attach_metadata
from memos.project_memory.add_store import json_value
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
        boundary = episode.get("boundary") or {}
        if boundary and not boundary.get("continues_previous"):
            # The member moved to other work: the previous Topic is no must-consider candidate
            # and no previous-Episode basis for attaching.
            episode = {**episode, "previous": None}
        computed: list[str] = []
        ranked, degraded = ranked_topics(
            self.store,
            episode,
            self.ctx.embedder,
            model_id=self.ctx.embedding_model_id,
            on_computed=computed.append,
        )
        candidates = self.store.read_candidates(
            [episode], partial(recall_candidates, ranked=ranked, degraded=degraded)
        )
        try:
            plan = organize_episode(
                self.ctx.hub,
                episode,
                candidates[episode["id"]],
                space,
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
        result = AddResult(target=AddStage.ORGANIZE_ENTRIES, data={"plan": plan})
        if computed:
            result.data["projection"] = (episode["episode_summary"], computed[0])
        return result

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
        if projection := result.data.get("projection"):
            # The worker fenced this write with advance_job. A replan rolls it back too.
            summary, vector = projection
            key = summary_key(summary, self.ctx.embedding_model_id, self.ctx.dim)
            cur.execute(
                sql.RESTORE_SUMMARY_VECTOR,
                (
                    vector,
                    job.episode_id,
                    job.space_id,
                    summary,
                    json_value({"status": "ready", "key": key}),
                ),
            )
