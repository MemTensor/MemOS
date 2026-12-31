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

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddJob, AddStage, JsonPart
from memos.project_memory.add_attachments import ensure_attachments
from memos.project_memory.add_commit import EpisodeFenceError
from memos.project_memory.add_extraction import extract_episode, jsonable
from memos.project_memory.add_index import summary_key, summary_vector
from memos.project_memory.add_layout import vector_values
from memos.project_memory.add_store import json_value
from memos.project_memory.entry_budget import remaining
from memos.project_memory.extract.timeline_checks import latest_user_sample
from memos.project_memory.judge import ModelError

from .common import (
    AddResult,
    AddStep,
    RetryLater,
    last_attempt,
    organize_result,
    set_organize_result,
)


logger = get_logger(__name__)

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
            # Drain pre-upgrade jobs already dispatched to S2 without extracting twice.
            return AddResult(target=AddStage.ORGANIZE_ENTRIES)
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
            last_attempt=last_attempt(job),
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
        for note in notes:
            if "fallback" in note and note["reason"].startswith("summary_"):
                logger.warning(
                    "Project Episode summary episode_id=%s window=%s reason=%s fallback=%s embedding=%s",
                    job.episode_id,
                    note.get("window"),
                    note["reason"],
                    note["fallback"],
                    embedding_status,
                )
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
        # Staged Episodes reach Formation without messages. Even a window with no drafts
        # can supply the user's language to a later Agent-only Episode.
        sample = result.get("user_language_sample")
        if sample is None:
            sample = latest_user_sample(episode["messages"])
        if data["extract"] and sample:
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

    def write(self, cur: Any, tx: Any, job: AddJob, result: AddResult) -> None:
        if result.data.get("summary") is None:
            return  # pre-upgrade S4 hand-off
        self.db.update_episode(
            tx, job.episode_id, result.data["summary"], vector_values(result.data["embedding"])
        )
