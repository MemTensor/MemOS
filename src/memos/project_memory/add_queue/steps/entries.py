"""S4 writes all drafts, including unfiled entries with empty topic_ids.

S3 stores either existing Topic assignments with generated metadata or an unfiled
Episode in organize_result.topic_plan. S4 refreshes entries, recalls related entries
across the Space, prepares merges and indexes, then writes the entries and receipt
in one transaction. Only after S4 finishes can background Formation read a staged
Episode. A job may therefore complete with an empty list of Topic ids.

The commit goes through the writer's entry lanes: other Episodes committing to the same Topic
in the meantime (new timeline, experiences or decisions, its sources and anchors) are no
conflict, and topics.version is not checked. A changed overview invalidates the generated text
and raises VersionConflictError: the stage fails and the job is
claimed again, which merges against the fresh rows (the third failure marks it failed). New
entries have stable ids, so the retry writes the same rows. organize_result.lanes records
which entry types were committed or skipped. A Topic deleted in the meantime ends the job
failed at once.
"""

from __future__ import annotations

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import AddJob, AddStage
from memos.project_memory.add_attachment import refresh_topic_plan
from memos.project_memory.add_commit import EpisodeFenceError, commit_changeset
from memos.project_memory.add_index import index_changeset
from memos.project_memory.add_merge import attach_metadata, prepare_merge
from memos.project_memory.add_store import json_value

from .common import AddResult, AddStep, organize_result, plan_episodes, stage_error
from .topics import commit_key


# Persist the count across S2 repairs. The third failure is terminal.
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
    for topic, episode in [
        (a["topic"]["id"] if "topic" in a else None, ep)
        for a in plan.get("assignments", [])
        for ep in a["episodes"]
    ] or [(None, e) for e in plan_episodes(plan)]:
        for draft in episode.get("drafts") or []:
            did = draft.get("draft_id")
            draft["committed"] = did not in failed_ids
            item = (written or {}).get(did, {})
            if not draft["committed"] and item.get("entries"):
                # A shared draft may have a distinct operation on each Topic.
                owners = item.get("owners", {})
                if owners:
                    local = set(owners.get(topic, item["entries"]))
                    if not local.intersection(failed_entries or ()):
                        draft["committed"] = True
                        continue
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
            raise EpisodeFenceError("The Episode has no entry plan")
        plan = refresh_topic_plan(self.store, plan, embedder=self.ctx.embedder)
        if plan["assignments"]:
            plan = attach_metadata(self.ctx.hub, plan)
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
                cur.execute(sql.CLEAR_ENTRY_FAILURES, (job.episode_id,))
            return
        data = organize_result(job)
        retry = data.get("retry") or {}
        round_ = int(retry.get("round") or 0) + 1
        drafts = _failed_drafts(result.data["changeset"], failures)
        failed = {eid for failure in failures for eid in failure.get("entry_ids", ())}
        written = result.data["changeset"].get("draft_entries", {})
        mapped = {eid for item in written.values() for eid in item["entries"]}
        if not drafts or failed - mapped or round_ >= MAX_ENTRY_RETRIES:
            reason = "VERSION_CONFLICT" if drafts and not failed - mapped else "PREPARE_FAILED"
            result.error = stage_error(job, reason, "项目记忆整理失败")
            return
        plan = _mark_committed(
            data.get("topic_plan") or {}, {d["draft_id"] for d in drafts}, written, failed
        )
        target = AddStage.ORGANIZE_ENTRIES
        if any(d["reason"] not in {"version_conflict", "entry_not_in_topic"} for d in drafts):
            target = AddStage.EXTRACT
        retry = {"round": round_, "drafts": drafts, "at": self.ctx.clock().isoformat()}
        cur.execute(
            sql.RETRY_ENTRIES,
            (
                int(target),
                json_value({"retry": retry, "topic_plan": plan}),
                job.episode_id,
                int(AddStage.DONE),
            ),
        )
        result.target = target
