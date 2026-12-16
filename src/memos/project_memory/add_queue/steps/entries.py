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
from memos.project_memory.add_store import json_value

from .common import AddResult, AddStep, organize_result
from .topics import commit_key


# Entry-level retries share one count with the whole-commit version conflicts (S4's own
# attempts); the third round that still fails drops those entries with a warning.
MAX_ENTRY_RETRIES = 3


def _failed_drafts(changeset: dict, failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The drafts behind the entries that failed, one item per draft, with a reason."""
    reasons: dict[str, str] = {}
    for failure in failures:
        reason = failure.get("reason") or "entry_failed"
        for entry_id in failure.get("entry_ids") or []:
            reasons.setdefault(entry_id, reason)
    out: dict[str, dict[str, Any]] = {}
    for draft_id, written in (changeset.get("draft_entries") or {}).items():
        entries = written.get("entries") or []
        reason = next((reasons[entry] for entry in entries if entry in reasons), None)
        if reason is None:
            continue
        out[draft_id] = {
            "draft_id": draft_id,
            "kind": written.get("kind") or "entry",
            "reason": reason,
        }
    return list(out.values())


def _mark_committed(
    plan: dict,
    failed_ids: set[str],
    written: dict | None = None,
    failed_entries: set[str] | None = None,
) -> dict:
    """Mark every plan draft except the failed ones as committed (S2 only repairs those)."""
    for assignment in plan.get("assignments") or []:
        for episode in assignment.get("episodes") or []:
            for draft in episode.get("drafts") or []:
                did = draft.get("draft_id")
                draft["committed"] = did not in failed_ids
                item = (written or {}).get(did, {})
                if not draft["committed"] and item.get("kind") == "experience":
                    entries = set(item["entries"])
                    failed = entries.intersection(failed_entries or ())
                    committed = set(draft.get("committed_entry_ids", ()))
                    draft["committed_entry_ids"] = sorted(committed | (entries - failed))
                    draft["retry_entry_ids"] = sorted(failed)
    return plan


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
            prepare_merge(self.ctx.hub, plan, store=self.store, embedder=self.ctx.embedder),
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
        failures = receipt.get("entries_failed") or []
        if not failures:
            if organize_result(job).get("entries_failed") is not None:
                cur.execute(
                    """UPDATE add_jobs SET organize_result = organize_result - 'entries_failed'
                       WHERE episode_id = %s""",
                    (job.episode_id,),
                )
            return
        data = organize_result(job)
        retry = data.get("retry") or {}
        round_ = int(retry.get("round") or 0) + 1
        drafts = _failed_drafts(result.data["changeset"], failures)
        if round_ > MAX_ENTRY_RETRIES or not drafts:
            # The retries are used up (or there is no draft to repair): the entries are
            # dropped, and the job ends with the entries that were committed.
            warnings = [
                *(data.get("warnings") or []),
                *(f"ENTRY_DROPPED:{item['kind']}:{item['reason']}" for item in drafts),
            ]
            cur.execute(
                """UPDATE add_jobs
                   SET organize_result = (organize_result - 'retry') || %s::jsonb
                   WHERE episode_id = %s""",
                (json_value({"warnings": list(dict.fromkeys(warnings))}), job.episode_id),
            )
            return
        # The committed entries stand; the failed drafts go back to S2 for a targeted repair
        # and S3 hands them to S4 again. advance_job already moved the job to DONE, so the
        # stage is moved back here (and the attempted round is kept in organize_result.retry).
        plan = _mark_committed(
            data.get("topic_plan") or {},
            {d["draft_id"] for d in drafts},
            result.data["changeset"].get("draft_entries"),
            {eid for failure in failures for eid in failure.get("entry_ids") or []},
        )
        cur.execute(
            """UPDATE add_jobs
               SET stage = %s, attempt = 0, error = NULL, lease_token = NULL,
                   lease_until = NULL, next_retry_time = NULL,
                   organize_result = (organize_result - 'retry' - 'entries_failed')
                       || %s::jsonb
               WHERE episode_id = %s AND stage = %s""",
            (
                int(AddStage.EXTRACT),
                json_value(
                    {
                        "retry": {
                            "round": round_,
                            "drafts": drafts,
                            "at": self.ctx.clock().isoformat(),
                        },
                        "topic_plan": plan,
                    }
                ),
                job.episode_id,
                int(AddStage.DONE),
            ),
        )
        result.target = AddStage.EXTRACT
