"""S4 writes all drafts, including unfiled entries with empty topic_ids.

S3 stores Topic assignments or an unfiled Episode in organize_result.topic_plan.
S4 publishes each overview independently of the concurrent entry merges. The final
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

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError
from memos.project_dbs.item import AddJob, AddStage, JsonPart
from memos.project_memory.add_attachment import refresh_topic_plan
from memos.project_memory.add_commit import EpisodeFenceError, commit_changeset
from memos.project_memory.add_extraction import jsonable
from memos.project_memory.add_identity import MessageIndex
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import attach_metadata, prepare_merge
from memos.project_memory.add_store import json_value
from memos.project_memory.config import s4_settings
from memos.project_memory.entry_checkpoint import online
from memos.project_memory.entry_conflicts import (
    observe,
    retry_reason,
    retryable,
    start_s4,
    wait_events,
)
from memos.project_memory.entry_hot import (
    acquire,
    carry_deferred,
    counts,
    mute_deferred,
    queues,
    registration,
)
from memos.project_memory.entry_progress import _failed_drafts
from memos.project_memory.entry_progress import _mark_committed as _mark_committed
from memos.project_memory.entry_publish import prepare_entries
from memos.project_memory.entry_quota import conflict_error, exhausted, snapshot_error
from memos.project_memory.entry_retry import provider_deadline, request_outage, retry_delay
from memos.project_memory.extract.repair import repair_draft
from memos.project_memory.extract.timeline_checks import language_samples

from .common import (
    AddResult,
    AddStep,
    RetryLater,
    organize_result,
    plan_episodes,
    set_organize_result,
    stage_error,
)
from .topics import commit_key


logger = get_logger(__name__)
SKIP_REPAIR = {"version_conflict", "entry_not_in_topic", "model_call_failed"}


class EntryStep(AddStep):
    """Merge the decisions and experiences of the Episode into its topics.

    work: refresh the attached Topics, merge and embed; the target is DONE.
    write: commit_changeset with the entry writes and the receipts.
    """

    stage = AddStage.ORGANIZE_ENTRIES

    def _wait(self) -> AddResult:
        return AddResult(
            target=self.stage,
            retry=RetryLater(
                timedelta(
                    seconds=random.uniform(
                        s4_settings().wait_min_seconds, s4_settings().wait_max_seconds
                    )
                ),
                reason="HOT_QUEUE_WAIT",
            ),
        )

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
            return self._wait()
        data = (
            organize_result(job)
            if getattr(job, "organize_result", None)
            else episode.get("organize_result") or {}
        )
        retry = data.get("retry") or {}
        skipped = {did for group in deferred for did in group["drafts"]}
        if retry.get("status") != "repaired" and any(
            item.get("reason") not in SKIP_REPAIR and item["draft_id"] not in skipped
            for item in retry.get("drafts", ())
        ):
            repaired = self._repair(job, data, skipped)
            if repaired.error:
                return repaired
            if repaired.target == AddStage.ORGANIZE_TOPICS:
                return AddResult(target=AddStage.DONE, data={"reattach": True})
            # Independent publications read their own committed copy of the plan.
            # Persist repairs before starting them, fenced by the current claim.
            with self.store.transaction() as cur:
                cur.execute(sql.lock_add_job(), (job.episode_id,))
                cur.execute(
                    sql.SAVE_ENTRY_REPAIR,
                    (
                        json_value([d.model_dump(mode="json") for d in job.drafts]),
                        json_value({k: data[k] for k in ("topic_plan", "retry")}),
                        job.episode_id,
                        job.lease_token,
                    ),
                )
                if not cur.rowcount:
                    raise LeaseLostError("S4 repair lost ownership")
            plan = data["topic_plan"]
            if deferred:
                mute_deferred(plan, deferred)
        if hot.get("keys"):
            plan["queued_overwrites"] = [
                f["overwrite"] for f in data.get("entries_failed", []) if f.get("overwrite")
            ]
        with online(self.store, job, plan):
            changeset = prepare_entries(self.ctx, plan, self._prepare, job=job, deferred=deferred)
            if hot.get("keys"):
                # advance_job consumes the lease before the unfiled commit. Its
                # transaction still owns the Space gate, so carry the acquired roots.
                changeset["held_entries"] = queues.held(job.space_id, job.lease_token)
            carry_deferred(changeset, deferred)
            return AddResult(target=AddStage.DONE, data={"changeset": changeset})

    def _repair(
        self, job: AddJob, data: dict[str, Any], skipped: set[str] | None = None
    ) -> AddResult:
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
                    if reason in SKIP_REPAIR or (skipped and draft_id in skipped):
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
                target=AddStage.DONE,
                error=stage_error(job, "PREPARE_FAILED", "项目记忆整理失败"),
                data={
                    "failure_fields": {"failure_phase": "repair", "error_type": "MissingRetryDraft"}
                },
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
        if result.data.get("reattach"):
            # Only a fully detached carrier needs fresh assignment. Its S2 output survives.
            cur.execute(sql.REASSIGN_ENTRY_JOB, (job.episode_id,))
            result.target = AddStage.ORGANIZE_TOPICS
            return
        receipt = commit_changeset(
            cur, job.episode_id, result.data["changeset"], key=commit_key(job)
        )
        job.topic_ids = list(receipt["topic_ids"])
        if receipt.get("outcome") == "skipped" and receipt.get("rejected_decisions"):
            # Mirror the discarded drafts in the queue's completion event.
            job.drafts = []
        data = organize_result(job)
        changes = result.data["changeset"]
        plan = receipt.get("remaining_plan") or data.get("topic_plan") or {}
        failures = receipt.get("entries_failed") or []
        start_s4(plan, self.ctx.clock().timestamp(), getattr(job, "stage_events", None))
        if not changes.get("conflict_accounted"):
            result.data["conflict_events"] = observe(
                plan, changes, failures, self.ctx.clock().timestamp()
            )
        else:
            result.data["conflict_events"] = wait_events(
                changes, changes.get("deferred_failures", [])
            )
        failures = retryable(plan, failures)
        pending = receipt.get("pending_overviews", [])
        if not failures and not pending:
            result.error = conflict_error(job, plan)
            if data.get("entries_failed") is not None and not result.error:
                cur.execute(sql.CLEAR_ENTRY_FAILURES, (job.episode_id,))
            return
        retry = data.get("retry") or {}
        # Historical round counters remain diagnostic only. Rolled-back claims
        # and queue deferrals are not attempted writes.
        waiting = set(receipt.get("waiting_overviews", ()))
        attempts = counts(retry, failures, [tid for tid in pending if tid not in waiting], 0)
        round_ = max(attempts.values(), default=1)
        drafts = _failed_drafts(result.data["changeset"], failures)
        failed = {eid for failure in failures for eid in failure.get("entry_ids", ())}
        written = result.data["changeset"].get("draft_entries", {})
        mapped = {eid for item in written.values() for eid in item["entries"]}
        invalid = bool((failures and not drafts) or failed - mapped)
        reason = "PREPARE_FAILED" if invalid else retry_reason(receipt, failures)
        if invalid:
            result.data["failure_fields"] = {
                "failure_phase": "commit",
                "error_type": "UnmappedEntry",
            }
            result.error = stage_error(job, reason, "项目记忆整理失败")
            return
        delay = None
        other = retry.get("other_attempts", {})
        if reason == "SNAPSHOT_CHANGED":
            snapshots = receipt["snapshot_attempts"]
            last = receipt["snapshot_exhausted"] and not failures
            if not last and not failures:
                delay = retry_delay(min(snapshots.values()) - 1)
            result.data["failure_fields"] = {
                "failure_phase": "partial",
                "snapshot_attempts": snapshots,
                "s4_elapsed_ms": receipt["s4_elapsed_ms"],
                "retry_exhausted": last,
                "retry_delay_ms": round(delay.total_seconds() * 1000) if delay else 0,
            }
            if last:
                result.error = snapshot_error(job, plan, snapshots)
                return
        elif reason not in {"VERSION_CONFLICT", "HOT_QUEUE_WAIT", "OVERVIEW_QUEUE_WAIT"}:
            other[reason] = other.get(reason, 0) + 1
            fields = {"failure_phase": "partial", "failure_count": other[reason]}
            result.data["failure_fields"] = fields
            last = other[reason] > s4_settings().prepare_retries
            if request_outage(failures):
                deadline = provider_deadline(job)
                fields["provider_deadline"] = deadline
                last = deadline <= job.update_time.timestamp()
                if other[reason] == s4_settings().max_retries + 1:
                    logger.warning(
                        "Project Add event=s4_service_retry episode_id=%s reason=%s attempt=%d",
                        job.episode_id,
                        reason,
                        other[reason],
                    )
            if last:
                fields["retry_exhausted"] = True
                result.error = exhausted(job, reason, other[reason] - 1)
                return
            # The timer belongs to the whole job. Never put independent
            # queued edits to sleep because their sibling needs a repair.
            if reason in {"PREPARE_FAILED", "MODEL_CALL_FAILED"} and not any(
                f.get("reason") == "version_conflict" for f in failures
            ):
                delay = retry_delay(other[reason] - 1)
                if "provider_deadline" in fields:
                    delay = min(
                        delay,
                        timedelta(
                            seconds=fields["provider_deadline"] - job.update_time.timestamp()
                        ),
                    )
            fields["retry_delay_ms"] = round(delay.total_seconds() * 1000) if delay else 0
        plan = _mark_committed(
            plan,
            {d["draft_id"] for d in drafts},
            written,
            failed,
            {k for f in failures for k in f.get("required", [])},
            failures=failures,
        )
        target = AddStage.ORGANIZE_ENTRIES
        result.data["retry_reason"] = reason
        retry = {
            "reason": reason,
            "counts": attempts,
            "other_attempts": other,
            "delay_ms": round(delay.total_seconds() * 1000) if delay else 0,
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
                                "until", self.ctx.clock().timestamp() + s4_settings().hot_seconds
                            ),
                            previous=data.get("s4_hot"),
                        ),
                        "entries_failed": failures,
                        "s4_checkpoint": data.get("s4_checkpoint", {}),
                        "s4_expirations": data.get("s4_expirations", 0),
                    }
                ),
                delay,
                job.episode_id,
                int(AddStage.DONE),
            ),
        )
        result.target = target
