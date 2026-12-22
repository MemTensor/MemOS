"""Publish S4 overviews and independent entry types as they finish, under the existing claim."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from copy import deepcopy
from typing import TYPE_CHECKING

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_attachment import _snapshots, refresh_topic_plan
from .add_commit import (
    EpisodeFenceError,
    ProjectionConflictError,
    _assert_witnesses,
    _bound_episodes,
    _fence,
    _write_topics,
)
from .add_index import index_changeset
from .add_merge import attach_metadata, prepare_merge
from .add_store import json_value, load_episode, read_space
from .config import enabled_entry_types
from .entry_budget import remaining
from .entry_groups import refresh_candidates
from .entry_progress import _failed_drafts, _mark_committed
from .types import time_key


if TYPE_CHECKING:
    from collections.abc import Callable

    from memos.project_dbs.item import AddJob

    from .add_queue.steps.common import StepContext
    from .formation_run import FormationRun


def _drafts(plan):
    for assignment in plan["assignments"]:
        for episode in assignment["episodes"]:
            yield from episode["drafts"]


def _prepare(ctx: StepContext, plan: dict, kind: str) -> dict:
    # Skip unrelated recall and embedding calls. Keep Decision drafts as Timeline context.
    for draft in _drafts(plan):
        if draft["kind"] != kind:
            draft["committed"] = True
    for a in plan["assignments"]:
        a.pop("metadata", None)
        a.pop("metadata_failed", None)
        a["overview_done"] = True
    plan = refresh_topic_plan(ctx.store, plan, embedder=ctx.embedder)
    changes = prepare_merge(
        ctx.hub, plan, entry_types=[kind], store=ctx.store, embedder=ctx.embedder
    )
    changes = index_changeset(
        changes, ctx.embedder, ctx.dim, model_id=ctx.embedding_model_id, cache=ctx.projection_cache
    )
    refresh_candidates(ctx.store, changes)
    # An entry alone must never expose a reserved Topic.
    changes["publishing"] = []
    return changes


def _overview(ctx: StepContext, plan: dict, assignment: dict) -> dict:
    """Refresh just the assigned Topic. No entry recall, processing or projection."""
    local = {**plan, "assignments": [deepcopy(assignment)], "warnings": []}
    local = attach_metadata(ctx.hub, local)
    # Omit existing entries from both sides of the diff. Only the header,
    # sources and anchors belong to this write, even during a model change.
    for field in ("decisions", "experiences", "timeline"):
        local["assignments"][0]["topic"][field] = []
    for draft in _drafts(local):
        draft["committed"] = True
    changes = prepare_merge(ctx.hub, local)
    changes["overview_only"] = True
    return index_changeset(
        changes, ctx.embedder, ctx.dim, model_id=ctx.embedding_model_id, cache=ctx.projection_cache
    )


def _publish(ctx: StepContext, changes: dict, job: AddJob | None, run: FormationRun | None) -> list:
    """Entry writes and the exact replay boundary must survive or roll back together."""
    remaining()
    space = changes["space_id"]
    owner = run.owner if run else job.episode_id
    field = "formation_plan" if run else "topic_plan"
    with ctx.store.transaction() as cur:
        scope = read_space(cur, space, lock=True)
        row = load_episode(cur, owner, lock=True)
        if not row or row["space_id"] != space:
            raise EpisodeFenceError("S4 owner no longer belongs to this Space")
        _fence(scope, row["accept_time"])
        plan = row["organize_result"].get(field) if run else row["topic_plan"]
        bound = plan
        assignment = None
        if changes.get("overview_only"):
            (edit,) = changes["topics"]
            tid = edit["topic"]["id"]
            assignment = next(
                (a for a in (plan or {}).get("assignments", []) if a["topic"]["id"] == tid), None
            )
            if not assignment:
                raise EpisodeFenceError("Overview no longer belongs to this assignment")
            bound = {**plan, "assignments": [assignment]}
        scoped = _bound_episodes(cur, changes, bound)
        for ep in scoped.values():
            _fence(scope, ep["accept_time"])
            _assert_witnesses(cur, ep)
        accepted = min((ep["accept_time"] for ep in scoped.values()), key=time_key)
        key = (
            f"formation:{space}:{changes['formation']['version']}"
            if run
            else f"{owner}:{job.lease_token}"
        )
        _, _, failures = _write_topics(cur, changes, scoped, accepted, key)
        if assignment is not None:
            if not changes.get("pending_overviews"):
                assignment["overview_done"] = True
                assignment.pop("metadata", None)
                assignment.pop("metadata_failed", None)
        else:
            _mark_committed(
                plan,
                {d["draft_id"] for d in _failed_drafts(changes, failures)},
                changes["draft_entries"],
                {eid for f in failures for eid in f["entry_ids"]},
                {eid for f in failures for eid in f.get("required", [])},
                only_written=True,
            )
        # retry_job keeps fenced progress when the claim has a checkpoint,
        # even if no entry model has finished its first call yet.
        progress = {field: plan}
        if not run and "s4_checkpoint" not in row["organize_result"]:
            progress["s4_checkpoint"] = {}
        payload = json_value(progress)
        if run:
            run._check(cur)
            cur.execute(sql.MERGE_ORGANIZE_RESULT, (payload, owner))
        else:
            cur.execute(sql.SAVE_ENTRY_CHECKPOINT, (payload, owner, job.lease_token))
            if not cur.rowcount:
                raise LeaseLostError("Entry publication lost ownership")
        remaining()
        return failures


def prepare_entries(
    ctx: StepContext,
    plan: dict,
    finish: Callable[[dict], dict],
    *,
    job: AddJob | None = None,
    run: FormationRun | None = None,
) -> dict:
    """Publish each overview and entry type independently under one S4 claim.

    Intermediate transactions persist only their own progress. The final writer
    handles receipts, cleanup and retry accounting, including hot-key deferrals.
    """
    if not plan.get("attachment") or not (run or getattr(job, "lease_token", None)):
        return finish(plan)
    kinds = enabled_entry_types() & {d["kind"] for d in _drafts(plan) if not d.get("committed")}
    headers = [a for a in plan["assignments"] if not a.get("overview_done")]
    if headers:
        ids = [a["topic"]["id"] for a in headers]
        with ctx.store.transaction(readonly=True) as cur:
            snapshots = _snapshots(cur, plan["space_id"], ids)
        if snapshots.keys() != set(ids):
            raise EpisodeFenceError("Missing assigned Topic")
        headers = [{**a, "topic": snapshots[a["topic"]["id"]]} for a in headers]
    failures, written, model_failures = [], {}, []
    pending = []
    invalid = False
    error = None
    workers = max(1, len(kinds) + min(4, len(headers)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="s4-entry") as pool:
        futures = {
            pool.submit(copy_context().run, _prepare, ctx, deepcopy(plan), kind): kind
            for kind in kinds
        }
        for assignment in headers:
            futures[pool.submit(copy_context().run, _overview, ctx, plan, assignment)] = None
        for future in as_completed(futures):
            try:
                changes = future.result()
                if changes.get("overview_only"):
                    _publish(ctx, changes, job, run)
                    pending.extend(changes.get("pending_overviews", []))
                    if changes["topics"][0].get("metadata_failed"):
                        invalid = True
                else:
                    for attempt in range(2):
                        if changes.get("model_failures"):
                            model_failures.extend(changes["model_failures"])
                            break
                        if not changes["draft_entries"]:
                            break
                        try:
                            failures.extend(_publish(ctx, changes, job, run))
                            break
                        except ProjectionConflictError:
                            # A sibling installed the initial vector model.
                            if attempt:
                                raise
                            changes = _prepare(ctx, deepcopy(plan), futures[future])
                    written.update(changes["draft_entries"])
                plan["warnings"].extend(changes["warnings"])
            except Exception as exc:
                # Still publish independent siblings before handing back a failed claim.
                error = error or exc
    if error:
        raise error
    # Suppress all model calls in the final pass. Failed operations are retried
    # from the durable plan, not from this temporary copy.
    for assignment in plan["assignments"]:
        assignment["overview_done"] = True
        assignment.pop("metadata", None)
        assignment.pop("metadata_failed", None)
    for draft in _drafts(plan):
        if draft["kind"] in kinds:
            draft["committed"] = True
    plan["warnings"] = list(dict.fromkeys(plan["warnings"]))
    result = finish(plan)
    result["pending_overviews"] = pending
    result["metadata_failed"] = invalid
    result["draft_entries"].update(written)
    result["early_failures"] = failures
    result["model_failures"] = model_failures
    return result
