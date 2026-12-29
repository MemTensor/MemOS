"""S3 chooses existing Topics and persists the plan for S4, including unfiled drafts."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_dbs import sql
from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_algorithm import organize_episode, recall_candidates
from memos.project_memory.add_attachment import attach_plan
from memos.project_memory.add_commit import EpisodeFenceError
from memos.project_memory.add_index import ranked_topics, summary_key
from memos.project_memory.add_store import json_value
from memos.project_memory.formation_policy import COLD_TOPICS

from .common import AddResult, AddStep


if TYPE_CHECKING:
    from collections.abc import Callable

    from memos.project_memory.add_algorithm import RecallIndex

    from .common import StepContext


def commit_key(job: AddJob) -> str:
    """The receipt key of a commit made under this claim."""
    return f"{job.episode_id}:{job.lease_token}"


def _recall_input(episode: dict) -> dict:
    boundary = episode.get("boundary") or {}
    if boundary and not boundary.get("continues_previous"):
        # A change of work removes both the guaranteed slot and the previous-Episode basis.
        return {**episode, "previous": None}
    return episode


def recall_topic_snapshot(
    ctx: StepContext,
    episodes: list[dict],
    *,
    on_computed: Callable[[str], None] | None = None,
) -> tuple[dict[str, list[dict]], set[str], dict[str, int]]:
    """Rank S3 and Formation candidates against one shared Space snapshot."""
    scoped = [_recall_input(ep) for ep in episodes]
    # Index queries and any embedding calls must finish before the snapshot transaction.
    rankings = {
        ep["id"]: ranked_topics(
            ctx.store, ep, ctx.embedder, model_id=ctx.embedding_model_id, on_computed=on_computed
        )
        for ep in scoped
    }

    def rank(episode: dict, index: RecallIndex) -> list[dict]:
        ranked, degraded = rankings[episode["id"]]
        return recall_candidates(episode, index, ranked=ranked, degraded=degraded)

    return ctx.store.read_candidate_snapshot(scoped, rank)


class TopicStep(AddStep):
    """Persist assignments for S4."""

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
        computed: list[str] = []
        candidates, _, counts = recall_topic_snapshot(
            self.ctx, [episode], on_computed=computed.append
        )
        plan = organize_episode(
            self.ctx.hub,
            episode,
            candidates[episode["id"]],
            space,
        )
        if plan["staging"] and episode["id"] in counts:
            count = counts[episode["id"]]
            plan["staging"].update(participant_topic_count=count, cold_start=count < COLD_TOPICS)
        current_space = self.store.read_space(job.space_id)
        if current_space is None:
            raise EpisodeFenceError("The Space was removed")
        cleared = current_space.get("clear_time")
        if cleared is not None and cleared >= episode["accept_time"]:
            return AddResult(target=AddStage.DONE)
        result = AddResult(target=AddStage.ORGANIZE_ENTRIES, data={"plan": plan})
        if computed:
            result.data["projection"] = (episode["episode_summary"], computed[0])
        return result

    def write(self, cur: Any, tx: Any, job: AddJob, result: AddResult) -> None:
        if plan := result.data.get("plan"):
            # Let a stale snapshot roll back the advance and all partial attachment writes.
            attach_plan(cur, plan, carrier_id=job.episode_id)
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
