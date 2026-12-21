"""Publish independent S4 entry types as they finish, under the existing claim."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from contextvars import copy_context
from copy import deepcopy
from typing import TYPE_CHECKING

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_attachment import refresh_topic_plan
from .add_commit import (
    EpisodeFenceError,
    ProjectionConflictError,
    _assert_witnesses,
    _bound_episodes,
    _fence,
    _write_topics,
)
from .add_index import index_changeset
from .add_merge import prepare_merge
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
    # A multi-Topic Formation can include shells with no entries of this kind.
    changes["publishing"] = [
        a["topic"]["id"]
        for a in plan["assignments"]
        if any(
            item.get("entries") and not item.get("unresolved")
            for ep in a["episodes"]
            for d in ep["drafts"]
            if (item := changes["draft_entries"].get(d["draft_id"]))
        )
    ]
    return changes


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
        scoped = _bound_episodes(cur, changes, plan)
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
        _mark_committed(
            plan,
            {d["draft_id"] for d in _failed_drafts(changes, failures)},
            changes["draft_entries"],
            {eid for f in failures for eid in f["entry_ids"]},
            {eid for f in failures for eid in f.get("required", [])},
            only_written=True,
        )
        payload = json_value({field: plan})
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
    """Only attached multi-kind jobs need intermediate transactions.

    The final transaction still owns the overview, receipts, cleanup and retry accounting.
    Never pass temporary hot-key deferrals to the durable progress update.
    """
    if not plan.get("attachment") or not (run or getattr(job, "lease_token", None)):
        return finish(plan)
    kinds = enabled_entry_types() & {d["kind"] for d in _drafts(plan) if not d.get("committed")}
    if len(kinds) < 2:
        return finish(plan)
    failures, written, model_failures = [], {}, []
    error = None
    with ThreadPoolExecutor(max_workers=len(kinds), thread_name_prefix="s4-entry") as pool:
        futures = {
            pool.submit(copy_context().run, _prepare, ctx, deepcopy(plan), kind): kind
            for kind in kinds
        }
        for future in as_completed(futures):
            try:
                changes = future.result()
            except Exception as exc:
                # A provider failure cannot discard another type's successful result.
                error = error or exc
                continue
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
                    # The first sibling can install the initial vector model. Rebuild
                    # on that baseline outside the lock, reusing checked model calls.
                    if attempt:
                        raise
                    changes = _prepare(ctx, deepcopy(plan), futures[future])
            written.update(changes["draft_entries"])
            plan["warnings"].extend(changes["warnings"])
    if error:
        raise error
    # The final writer handles the existing partial-failure protocol. Don't call
    # models a second time for failed drafts during this same attempt.
    for draft in _drafts(plan):
        if draft["kind"] in kinds:
            draft["committed"] = True
    plan["warnings"] = list(dict.fromkeys(plan["warnings"]))
    result = finish(plan)
    result["draft_entries"].update(written)
    result["early_failures"] = failures
    result["model_failures"] = model_failures
    return result
