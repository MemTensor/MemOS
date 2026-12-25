"""Project task receipts include detached Formation after the queue reaches DONE."""

from __future__ import annotations

from collections import defaultdict
from typing import TYPE_CHECKING, Any

from memos.project_dbs import sql
from memos.project_dbs.item import AddStage, add_status


if TYPE_CHECKING:
    from memos.project_dbs.item import AddJob


def _formation_members(cursor: Any, space: str, members: dict[str, dict]):
    """Resolve only live, same-Space bindings, including pre-upgrade missing receipts."""
    cursor.execute(sql.BOUND_ASSIGNMENTS, (space, list(members)))
    bound = {row["id"]: row["topic_ids"] for row in cursor.fetchall()}
    ids = {tid for tids in bound.values() for tid in tids}
    if not ids:
        return  # Cleared or deleted while the plan was still present.
    cursor.execute(sql.COMMIT_TOPIC_HEADERS, (space, list(ids)))
    headers = {row["id"]: row["extra"] for row in cursor.fetchall()}
    owners = dict(members)
    for eid, data in members.items():
        targets = set(bound.get(eid, ())) & headers.keys()
        if not targets:
            continue
        owner = (data.get("staged") or {}).get("formation_owner")
        if owner and not data.get("formation_plan"):
            # An isolated retry has its own plan and no longer shares the budget.
            if owner not in owners:
                cursor.execute(sql.load_episode(False), (owner,))
                row = cursor.fetchone()
                owners[owner] = row["organize_result"] if row and row["space_id"] == space else {}
            data = owners[owner] or {}
        plan = data.get("formation_plan") or {}
        attachment = plan.get("attachment") or {}
        published = set()
        for tid in targets:
            extra = headers[tid]
            # A pre-existing Topic is visible even before this batch writes to it.
            # Count it only after the batch has stamped its own commit key.
            if extra.get("committed_at") and (
                extra.get("created_by_episode_id") == eid
                or tid in attachment.get("created_topic_ids", ())
                or (
                    extra.get("last_commit_key")
                    and extra["last_commit_key"] == attachment.get("key")
                )
            ):
                published.add(tid)
        yield published, data.get("formation_run") if plan else None


def task_result(cursor: Any, jobs: list[AddJob]) -> tuple[str, list[str], dict | None]:
    """Keep queue stages intact. A retry can still finish a failed Formation via flush."""
    states = set()
    topics = set()
    error = None
    pending = defaultdict(dict)
    for job in jobs:
        topics.update(job.topic_ids)
        if job.stage != AddStage.DONE:
            states.add(add_status(job.stage))
            if job.stage == AddStage.FAILED and job.error and not error:
                error = job.error.model_dump(mode="json") or None
            continue

        data = job.organize_result.model_extra if job.organize_result else {}
        if data.get("formation_error") and not data.get("formation_partial"):
            states.add("failed")
            error = error or data["formation_error"]
            continue
        staged = data.get("staged") or {}
        plan = data.get("formation_plan")
        # A batch owner may already have settled its own assignments while
        # another member retries. Conversely, partial IDs do not settle a job.
        if job.topic_ids and data.get("formation_partial") is False:
            continue
        if (
            plan
            or data.get("formation_partial")
            or (staged.get("status") == "moved" and not job.topic_ids)
        ):
            # Only the batch owner holds the plan. An Episode binding can predate
            # publication, and a batch receipt can include another task's Topics.
            pending[job.space_id][job.episode_id] = data
        elif staged.get("status") == "active" and job.drafts:
            planning = data.get("formation_planning") or {}
            if planning.get("failures", 0) >= 3:
                states.add("failed")
                error = error or {"reason": planning.get("reason") or "FORMATION_FAILED"}
            elif planning or staged.get("awaiting_formation"):
                states.add("running")

    for space, members in pending.items():
        for published, run in _formation_members(cursor, space, members):
            topics.update(published)
            if run and run.get("reason") != "VERSION_CONFLICT" and run.get("failures", 0) >= 3:
                states.add("failed")
                error = error or {"reason": run.get("reason") or "FORMATION_FAILED"}
            else:
                states.add("running")

    status = "running" if "running" in states else "failed" if "failed" in states else "completed"
    return status, sorted(topics), error if status == "failed" else None
