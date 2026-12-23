"""S2 extract: Drafts, the trajectory summary and its vector of a segmented Episode.

`extract_episode` reads the Episode's messages (and the previous Episode's, for drafts the
member adopted from an earlier Agent proposal) and returns verified Drafts, the summary, the
resource anchors and notes on dropped drafts. S2 is not gated on the previous Episode: its
summary is passed to the model when it is already extracted.

Every completed window is saved under the live S2 lease. Partial kinds stay in memory
until the normal retry path saves them. The stage transaction alone publishes the final result.

A summary-vector failure is retried by the stage; on the last try the summary is kept without
a vector and EVIDENCE_EMBEDDING_UNAVAILABLE is noted.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddJob, AddStage, JsonPart
from memos.project_memory.add_attachments import ensure_attachments
from memos.project_memory.add_commit import EpisodeFenceError
from memos.project_memory.add_extraction import extract_episode, jsonable
from memos.project_memory.add_identity import MessageIndex
from memos.project_memory.add_index import summary_key, summary_vector
from memos.project_memory.add_layout import vector_values
from memos.project_memory.add_store import json_value
from memos.project_memory.entry_budget import remaining
from memos.project_memory.extract.repair import repair_draft
from memos.project_memory.extract.timeline_checks import language_samples, latest_user_sample
from memos.project_memory.judge import ModelError

from .common import (
    AddResult,
    AddStep,
    RetryLater,
    last_attempt,
    organize_result,
    plan_episodes,
    set_organize_result,
    stage_error,
)


# An Episode whose attachments are still parsing is re-delivered this long after S2.
ATTACHMENT_RETRY_SECONDS = timedelta(seconds=30)


class ExtractStep(AddStep):
    """Extract the Drafts and the trajectory summary of the Episode.

    work: the Drafts go to job.drafts and the extraction notes to organize_result; the target
    is ORGANIZE_TOPICS (stage 3), or DONE when nothing was drafted (no drafts: skipped).
    write: update_episode with the summary and its vector.
    """

    stage = AddStage.EXTRACT

    def work(self, job: AddJob) -> AddResult:
        data = organize_result(job)
        if data.get("retry"):
            # Repair only the named drafts. Still-bound plans go straight back to S4.
            return self._repair(job, data)
        pending = ensure_attachments(self.ctx.attachments, job.episode_id)
        if pending:
            # Extraction reads the parsed text: re-deliver in ~30s until the Episode's
            # attachments are done or failed, without consuming an attempt of this stage.
            return AddResult(
                target=self.stage,
                retry=RetryLater(
                    ATTACHMENT_RETRY_SECONDS,
                    reason="ATTACHMENTS_PENDING",
                ),
            )
        episode = self.store.load_episode(job.episode_id)
        if episode is None:
            raise EpisodeFenceError("The Episode no longer exists")
        previous = episode.get("previous") or {}
        # An interrupted run resumes at the first window its checkpoint has not completed;
        # the drafts it kept are the ones already verified.
        saved = data.get("extract") or {}
        checkpoint = None
        if saved.get("version"):
            checkpoint = {**saved, "drafts": [part.model_dump(mode="json") for part in job.drafts]}

        def persist(state: dict[str, Any]) -> None:
            drafts = state["drafts"]
            job.drafts = [JsonPart.model_validate(draft) for draft in drafts]
            progress = {k: v for k, v in state.items() if k != "drafts"}
            complete = state["windows_done"] == state["window"]["index"]
            if complete:
                # The completed window is already folded into drafts, summary and carry.
                progress.pop("window")
            data["extract"] = progress
            set_organize_result(job, jsonable(data))
            if complete:
                self._checkpoint(job, progress, drafts)

        result = extract_episode(
            self.ctx.hub,
            episode,
            episode["messages"],
            previous.get("messages"),
            input_budget=self.ctx.input_budget,
            experience_extra_budget=self.ctx.experience_extra_budget,
            checkpoint=checkpoint,
            on_window=persist,
        )
        warnings = list(data.get("warnings") or [])
        summary = result["episode_summary"] or None
        job.drafts = [JsonPart.model_validate(draft) for draft in jsonable(result["drafts"])]
        try:
            vector = summary_vector(self.ctx.embedder, summary, self.ctx.dim)
            embedding_status = "ready" if vector else "skipped"
        except ModelError:
            embedding_status = "failed"
            if not last_attempt(job):
                # retry_job saves the verified drafts and the final result together
                # under this lease. Keep the input guard, not the pre-gate drafts.
                progress = data["extract"]
                data["extract"] = {
                    key: progress[key]
                    for key in ("version", "reading", "windows_done")
                    if key in progress
                }
                data["extract"]["final"] = {k: v for k, v in result.items() if k != "drafts"}
                data["extract"]["embedding"] = {"status": "failed"}
                set_organize_result(job, jsonable(data))
                raise
            # On the last try the Episode keeps its summary without a vector.
            warnings.append("EVIDENCE_EMBEDDING_UNAVAILABLE")
            vector = None
        notes = result.get("draft_notes") or []
        data["anchors"] = result["anchors"]
        # No window (no messages) leaves nothing to record about windowing.
        data["extract"] = (
            {
                "at": self.ctx.clock().isoformat(),
                "status": result["extract_status"],
                "embedding": {
                    "status": embedding_status,
                    "key": summary_key(summary, self.ctx.embedding_model_id, self.ctx.dim),
                },
                "windows_done": result["windows_done"],
                "carry": result["carry"],
                # Dropped or rewritten drafts and why, so a review can see what was lost.
                "draft_notes": notes,
            }
            if result["windows_done"]
            else None
        )
        # Staged Episodes have no messages when they later reach Formation.
        if result["drafts"] and (sample := latest_user_sample(episode["messages"])):
            data["extract"]["user_language_sample"] = sample
        data["warnings"] = [*warnings, *(f"DRAFT_{note['reason'].upper()}" for note in notes)]
        set_organize_result(job, jsonable(data))
        target = AddStage.ORGANIZE_TOPICS if job.drafts else AddStage.DONE
        return AddResult(target=target, data={"summary": summary, "embedding": vector})

    def _checkpoint(self, job: AddJob, progress: dict, drafts: list[dict]) -> None:
        """Once per complete window, without advancing S2 or publishing a summary."""
        with self.store.transaction() as cur:
            cur.execute(sql.lock_add_job(), (job.episode_id,))
            remaining()
            cur.execute(
                sql.SAVE_EXTRACT_CHECKPOINT,
                (
                    json_value(drafts),
                    json_value(jsonable(progress)),
                    job.episode_id,
                    job.lease_token,
                ),
            )
            if not cur.rowcount:
                raise LeaseLostError("Extraction checkpoint lost ownership")

    def _repair(self, job: AddJob, data: dict[str, Any]) -> AddResult:
        """Fix the drafts S4 reported as failed and keep the rest marked committed.

        The plan carries every draft S4 merges; a repaired draft replaces its stored copy (in
        whatever Episode it belongs to), and the other drafts of the plan are marked committed
        so the next S4 does not merge them a second time."""
        retry = data["retry"]
        reasons = {
            item["draft_id"]: item.get("reason") or ""
            for item in retry.get("drafts") or []
            if isinstance(item, dict) and item.get("draft_id")
        }
        plan = data.get("topic_plan") or {}
        repaired: dict[str, dict] = {}
        for episode in plan_episodes(plan):
            samples = None
            for draft in episode.get("drafts") or []:
                draft_id = draft.get("draft_id")
                if draft_id in reasons and draft_id not in repaired:
                    reason = reasons[draft_id]
                    if reason in {"version_conflict", "entry_not_in_topic"}:
                        repaired[draft_id] = draft
                        continue
                    sample = episode.get("user_language_sample") or ""
                    if draft.get("kind") == "timeline" and draft.get("source_refs"):
                        # An earlier Turn may have a different request from the last one.
                        if samples is None:
                            source = self.store.load_episode(episode["id"])
                            index = MessageIndex(source["messages"] if source else [])
                            by_alias = language_samples(index.current)
                            samples = {}
                            for mid, rows in index.by_id.items():
                                for row in rows:
                                    sample_text = by_alias.get(row["message_id"], "")
                                    samples[mid, row.get("message_seq")] = sample_text
                                    if len(rows) == 1:
                                        samples[mid, None] = sample_text
                        ref = draft["source_refs"][0]
                        seq = ref.get("message_seq", draft.get("message_seq"))
                        sample = samples.get((ref["message_id"], seq), "")
                    repaired[draft_id] = repair_draft(
                        self.ctx.hub, draft, reason, user_language_sample=sample
                    )
        if not reasons or repaired.keys() != reasons.keys():
            return AddResult(
                target=AddStage.DONE, error=stage_error(job, "PREPARE_FAILED", "项目记忆整理失败")
            )
        for episode in plan_episodes(plan):
            drafts = []
            for draft in episode.get("drafts") or []:
                draft_id = draft.get("draft_id")
                if draft_id in repaired and not draft.get("committed"):
                    draft = {**repaired[draft_id], "committed": False}
                else:
                    draft["committed"] = True
                drafts.append(draft)
            episode["drafts"] = drafts
        data["topic_plan"] = plan
        target = AddStage.ORGANIZE_ENTRIES
        if attachment := plan.get("attachment"):
            stored = self.store.load_episode(job.episode_id)
            if (
                not stored
                or stored["space_id"] != job.space_id
                or attachment["owner"] != job.episode_id
            ):
                raise EpisodeFenceError("Invalid assignment owner")
            expected = {
                a["topic"]["id"]
                for a in plan["assignments"]
                if any(ep["id"] == job.episode_id for ep in a["episodes"])
            }
            if expected - set(stored["topic_ids"]):
                # Only a completely unbound carrier can be safely assigned again.
                if stored["topic_ids"] or plan.get("formation"):
                    raise EpisodeFenceError("Partially detached assignment")
                data.pop("topic_plan")
                job.topic_ids = []
                target = AddStage.ORGANIZE_TOPICS
        current = [part.model_dump(mode="json") for part in job.drafts]
        job.drafts = [
            JsonPart.model_validate(
                repaired.get(
                    part.get("draft_id"),
                    {**part, "committed": True} if target == AddStage.ORGANIZE_TOPICS else part,
                )
            )
            for part in current
        ]
        data["retry"] = {
            **retry,
            "status": "repaired",
            "at": self.ctx.clock().isoformat(),
            "repaired": sorted(repaired),
        }
        set_organize_result(job, jsonable(data))
        return AddResult(target=target)

    def write(self, cur: Any, tx: Any, job: AddJob, result: AddResult) -> None:
        if result.data.get("summary") is None:
            return  # a repair run keeps the summary extracted earlier
        self.db.update_episode(
            tx, job.episode_id, result.data["summary"], vector_values(result.data["embedding"])
        )
