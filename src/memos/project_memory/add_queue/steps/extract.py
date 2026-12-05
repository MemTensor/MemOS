"""S2 extract: Drafts, the trajectory summary and its vector of a segmented Episode.

`extract_episode` reads the Episode's messages (and the previous Episode's, for drafts the
member adopted from an earlier Agent proposal) and returns verified Drafts, the summary, the
resource anchors and notes on dropped drafts. S2 is not gated on the previous Episode: its
summary is passed to the model when it is already extracted.

A summary-vector failure is retried by the stage; on the last try the summary is kept without
a vector and EVIDENCE_EMBEDDING_UNAVAILABLE is noted.
"""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from memos.project_dbs.item import AddJob, AddStage, JsonPart
from memos.project_memory.add_attachments import ensure_attachments
from memos.project_memory.add_commit import EpisodeFenceError
from memos.project_memory.add_extraction import extract_episode, jsonable
from memos.project_memory.add_index import summary_vector
from memos.project_memory.add_layout import vector_values
from memos.project_memory.judge import ModelError

from .common import (
    AddResult,
    AddStep,
    RetryLaterError,
    last_attempt,
    organize_result,
    set_organize_result,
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
        pending = ensure_attachments(self.ctx.attachments, job.episode_id)
        if pending:
            # Extraction reads the parsed text: re-deliver in ~30s until the Episode's
            # attachments are done or failed, without consuming an attempt of this stage.
            raise RetryLaterError(
                ATTACHMENT_RETRY_SECONDS,
                count_attempt=False,
                reason=f"{pending} attachments still pending",
            )
        episode = self.store.load_episode(job.episode_id)
        if episode is None:
            raise EpisodeFenceError("The Episode no longer exists")
        previous = episode.get("previous") or {}
        data = organize_result(job)
        # An interrupted run resumes at the first window its checkpoint has not completed;
        # the drafts it kept are the ones already verified.
        checkpoint = {
            **(data.get("extract") or {}),
            "drafts": [part.model_dump(mode="json") for part in job.drafts],
        }

        def persist(state: dict[str, Any]) -> None:
            job.drafts = [JsonPart.model_validate(draft) for draft in state["drafts"]]
            data["extract"] = {
                "at": self.ctx.clock().isoformat(),
                "status": "drafted" if state["drafts"] else "skipped",
                "windows_done": state["windows_done"],
                "carry": state["carry"],
                "episode_summary": state["episode_summary"],
                "draft_notes": state["draft_notes"],
                "input_truncations": state["input_truncations"],
                "dropped_drafts": state["dropped_drafts"],
            }
            set_organize_result(job, jsonable(data))

        result = extract_episode(
            self.ctx.hub,
            episode,
            episode["messages"],
            previous.get("messages"),
            input_budget=self.ctx.input_budget,
            checkpoint=checkpoint,
            on_window=persist,
        )
        warnings = list(data.get("warnings") or [])
        summary = result["episode_summary"] or None
        try:
            vector = summary_vector(self.ctx.embedder, summary, self.ctx.dim)
        except ModelError:
            if not last_attempt(job):
                # The summary could not be stored with its vector: discard the window
                # checkpoint (and its drafts) so the retry extracts the Episode again
                # instead of completing on results it could not publish.
                job.drafts = []
                if isinstance(data.get("extract"), dict):
                    data["extract"] = {
                        **data["extract"],
                        "status": "skipped",
                        "windows_done": 0,
                        "carry": None,
                        "episode_summary": "",
                    }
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
                "windows_done": result["windows_done"],
                "carry": result["carry"],
                # Dropped or rewritten drafts and why, so a review can see what was lost.
                "draft_notes": notes,
            }
            if result["windows_done"]
            else None
        )
        data["warnings"] = [*warnings, *(f"DRAFT_{note['reason'].upper()}" for note in notes)]
        set_organize_result(job, jsonable(data))
        job.drafts = [JsonPart.model_validate(draft) for draft in jsonable(result["drafts"])]
        target = AddStage.ORGANIZE_TOPICS if job.drafts else AddStage.DONE
        return AddResult(target=target, data={"summary": summary, "embedding": vector})

    def write(self, cur: Any, tx: Any, job: AddJob, result: AddResult) -> None:
        self.db.update_episode(
            tx, job.episode_id, result.data["summary"], vector_values(result.data["embedding"])
        )
