"""S4 writes all drafts, including unfiled entries with empty topic_ids.

S3 stores either existing Topic assignments with generated metadata or an unfiled
Episode in organize_result.topic_plan. S4 refreshes entries, recalls related entries
across the Space and publishes each ready type to attached Topics. The final
transaction writes the receipt. Only after S4 finishes can background Formation read a staged
Episode. A job may therefore complete with an empty list of Topic ids.

The commit goes through the writer's entry lanes: other Episodes committing to the same Topic
in the meantime (new timeline, experiences or decisions, its sources and anchors) are no
conflict, and topics.version is not checked. Stale overviews are regenerated independently. New
entries have stable ids, so the retry writes the same rows. organize_result.lanes records
which entry types were committed or skipped. A Topic deleted in the meantime ends the job
failed at once.
"""

from __future__ import annotations

import random

from datetime import timedelta
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_attachment import refresh_topic_plan
from memos.project_memory.add_commit import EpisodeFenceError, commit_changeset
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import attach_metadata, prepare_merge
from memos.project_memory.add_store import json_value
from memos.project_memory.entry_checkpoint import online
from memos.project_memory.entry_hot import acquire, carry_deferred, counts, registration
from memos.project_memory.entry_progress import _failed_drafts
from memos.project_memory.entry_progress import _mark_committed as _mark_committed
from memos.project_memory.entry_publish import prepare_entries

from .common import AddResult, AddStep, RetryLaterError, organize_result, stage_error
from .topics import commit_key


# Persist the count across S2 repairs. The third failure is terminal.
MAX_ENTRY_RETRIES = 3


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
            raise EpisodeFenceError("The Episode has no entry plan")
        hot = episode.get("organize_result", {}).get("s4_hot") or {}
        deferred = []
        if hot.get("keys") and not acquire(
            self.store,
            job.space_id,
            job.episode_id,
            job.lease_token,
            hot["keys"],
            plan=plan,
            deferred=deferred,
        ):
            raise RetryLaterError(
                timedelta(seconds=random.uniform(1, 5)),
                count_attempt=False,
                reason="VERSION_CONFLICT",
            )
        with online(self.store, job, plan):
            changeset = prepare_entries(self.ctx, plan, self._prepare, job=job)
            carry_deferred(changeset, deferred)
            job.topic_ids = list(changeset["linked_topic_ids"])
            return AddResult(target=AddStage.DONE, data={"changeset": changeset})

    def _prepare(self, plan: dict) -> dict:
        plan = refresh_topic_plan(self.store, plan, embedder=self.ctx.embedder)
        if plan["assignments"]:
            plan = attach_metadata(self.ctx.hub, plan)
        changeset = index_changeset(
            prepare_merge(self.ctx.hub, plan, store=self.store, embedder=self.ctx.embedder),
            self.ctx.embedder,
            self.ctx.dim,
            model_id=self.ctx.embedding_model_id,
            cache=self.ctx.projection_cache,
        )
        from memos.project_memory.entry_groups import refresh_candidates

        refresh_candidates(self.store, changeset)
        return changeset

    def write(self, cur: Any, tx: Any, job: AddJob, result: AddResult) -> None:
        receipt = commit_changeset(
            cur, job.episode_id, result.data["changeset"], key=commit_key(job)
        )
        job.topic_ids = list(receipt["topic_ids"])
        failures = receipt.get("entries_failed") or []
        pending = receipt.get("pending_overviews", [])
        if not failures and not pending:
            if organize_result(job).get("entries_failed") is not None:
                cur.execute(sql.CLEAR_ENTRY_FAILURES, (job.episode_id,))
            return
        data = organize_result(job)
        retry = data.get("retry") or {}
        attempts = counts(retry, failures, pending, getattr(job, "attempt", 0))
        round_ = max(attempts.values(), default=1)
        drafts = _failed_drafts(result.data["changeset"], failures)
        failed = {eid for failure in failures for eid in failure.get("entry_ids", ())}
        written = result.data["changeset"].get("draft_entries", {})
        mapped = {eid for item in written.values() for eid in item["entries"]}
        invalid = bool((failures and not drafts) or failed - mapped)
        if invalid:
            reason = "PREPARE_FAILED"
        elif receipt.get("metadata_failed") or any(
            f.get("reason") == "model_call_failed" for f in failures
        ):
            reason = "MODEL_CALL_FAILED"
        elif all(f.get("reason") in {"version_conflict", "entry_not_in_topic"} for f in failures):
            reason = "VERSION_CONFLICT"
        else:
            reason = "PREPARE_FAILED"
        if invalid or round_ >= MAX_ENTRY_RETRIES:
            result.error = stage_error(job, reason, "项目记忆整理失败")
            return
        plan = receipt.get("remaining_plan") or _mark_committed(
            data.get("topic_plan") or {},
            {d["draft_id"] for d in drafts},
            written,
            failed,
            {k for f in failures for k in f.get("required", [])},
        )
        target = AddStage.ORGANIZE_ENTRIES
        if any(
            d["reason"] not in {"version_conflict", "entry_not_in_topic", "model_call_failed"}
            for d in drafts
        ):
            target = AddStage.EXTRACT
        result.data["retry_reason"] = reason
        retry = {
            "reason": reason,
            "counts": attempts,
            "round": round_,
            "drafts": drafts,
            "at": self.ctx.clock().isoformat(),
        }
        cur.execute(
            sql.RETRY_ENTRIES,
            (
                int(target),
                json_value(
                    {
                        "retry": retry,
                        "topic_plan": plan,
                        "s4_hot": registration(
                            result.data["changeset"],
                            failures,
                            (data.get("s4_hot") or {}).get(
                                "until", self.ctx.clock().timestamp() + 1200
                            ),
                        ),
                        "entries_failed": failures,
                        "s4_checkpoint": data.get("s4_checkpoint", {}),
                        "s4_expirations": data.get("s4_expirations", 0),
                    }
                ),
                job.episode_id,
                int(AddStage.DONE),
            ),
        )
        result.target = target
