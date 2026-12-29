"""Publish S4 overviews and independent entry types as they finish, under the existing claim."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
from contextvars import copy_context
from copy import deepcopy
from typing import TYPE_CHECKING

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_attachment import _plan_view, _snapshots, refresh_topic_plan
from .add_commit import (
    EpisodeFenceError,
    OverviewProjectionChangedError,
    ProjectionConflictError,
    _assert_witnesses,
    _bound_episodes,
    _fence,
    _write_topics,
)
from .add_index import index_changeset
from .add_merge import attach_metadata, prepare_merge
from .add_store import json_value, load_episode_header, lock_batch_jobs
from .config import enabled_entry_types, s4_settings
from .entry_budget import remaining
from .entry_conflicts import emit, lock_space, observe, retryable, start_s4
from .entry_groups import refresh_candidates
from .entry_hot import carry_deferred, registration, routes, targets
from .entry_progress import _failed_drafts, _mark_committed
from .entry_routing import record_scores, routed_assignments
from .publication_locks import publish_with_fallback
from .types import time_key


if TYPE_CHECKING:
    from memos.project_dbs.item import AddJob

    from .add_queue.steps.common import StepContext
    from .formation_run import FormationRun


logger = get_logger(__name__)
OVERVIEW_FIELDS = ("topic_summary", "topic_description")


def _claim_overviews(
    ctx: StepContext, plan: dict, job: AddJob | None, run: FormationRun | None
) -> dict[str, list[str]]:
    """Reserve only this owner's FIFO heads. Release the connection before any model work."""
    space = plan["space_id"]
    owner = run.owner if run else job.episode_id
    token = run.token if run else job.lease_token
    pending = {
        a["topic"]["id"]
        for a in plan["assignments"]
        if not a.get("overview_done")
        and any(field not in a.get("overview_fields", ()) for field in OVERVIEW_FIELDS)
    }
    with ctx.store.transaction() as cur:
        if not lock_space(cur, space, owner, "overview_claim", shared=True):
            raise LeaseLostError("Missing coordination Space")
        cur.execute(sql.lock_add_job(), (owner,))
        if not cur.fetchone():
            raise LeaseLostError("Lost S4 overview owner")
        # S3 and Formation register tickets under the same ordered Topic locks.
        # Elect from a fresh snapshot once any earlier registration has committed.
        cur.execute(sql.BOUND_TOPICS, (space, sorted(pending)))
        if {row["id"] for row in cur.fetchall()} != pending:
            raise EpisodeFenceError("Missing assigned Topic")
        cur.execute(sql.OVERVIEW_HEADS, (space, owner, owner))
        ready = {}
        for row in cur.fetchall():
            if row["tid"] not in pending:
                raise EpisodeFenceError("Overview no longer belongs to this assignment")
            ready.setdefault(row["tid"], []).append(row["field"])
        if ready:
            holder = {"s4_overview_holder": {"token": token, "fields": ready}}
            cur.execute(sql.HOT_HOLD, (json_value(holder), owner, token, token))
            if not cur.rowcount:
                raise LeaseLostError("Lost S4 overview ownership")
    return ready


def _drafts(plan):
    for assignment in plan["assignments"]:
        for episode in assignment["episodes"]:
            yield from episode["drafts"]


def _prepare(ctx: StepContext, plan: dict, kind: str, selected: set[str]) -> dict:
    # Only routed Decisions may provide context for Timeline.
    if pending := set(plan.get("pending_routes", ())):
        for assignment in plan["assignments"]:
            for episode in assignment["episodes"]:
                episode["drafts"] = [d for d in episode["drafts"] if d["draft_id"] not in pending]
    for draft in _drafts(plan):
        if draft["kind"] != kind or draft["draft_id"] not in selected:
            draft["committed"] = True
    for a in plan["assignments"]:
        a.pop("metadata", None)
        a.pop("metadata_failed", None)
        a["overview_done"] = True
    plan = refresh_topic_plan(ctx.store, plan, embedder=ctx.embedder)
    changes = _merge_entries(ctx, plan, kind=kind)
    # An entry alone must never expose a reserved Topic.
    changes["publishing"] = []
    return changes


def _merge_entries(ctx: StepContext, plan: dict, *, kind: str | None = None) -> dict:
    changes = prepare_merge(
        ctx.hub, plan, entry_types=[kind] if kind else None, store=ctx.store, embedder=ctx.embedder
    )
    changes = _project(ctx, changes)
    refresh_candidates(ctx.store, changes)
    return changes


def _overview(ctx: StepContext, local: dict) -> dict:
    """Generate one assigned overview and any requested scores without entry recall."""
    target = local["overview_field"]
    pending = set(local.get("pending_routes", ())) if target == "topic_summary" else set()
    scores = {} if any(d["draft_id"] in pending for d in _drafts(local)) else None
    local = attach_metadata(ctx.hub, local, route_scores=scores, field=target)
    # Omit existing entries from both sides of the diff. Only the header,
    # sources and anchors belong to this write, even during a model change.
    for field in ("decisions", "experiences", "timeline"):
        local["assignments"][0]["topic"][field] = []
    for draft in _drafts(local):
        draft["committed"] = True
    changes = prepare_merge(ctx.hub, local)
    changes["overview_only"] = True
    changes["overview_field"] = target
    # A failed summary must not freeze an empty routing decision. A valid
    # summary with omitted scores can still use the normal conservative fallback.
    if scores is not None and not changes["topics"][0].get("metadata_failed"):
        changes["route_scores"] = scores
    return changes


def _project(ctx: StepContext, changes: dict) -> dict:
    return index_changeset(
        changes, ctx.embedder, ctx.dim, model_id=ctx.embedding_model_id, cache=ctx.projection_cache
    )


def _publish_field(
    ctx: StepContext, changes: dict, job: AddJob | None, run: FormationRun | None
) -> dict:
    """Do not block the coordinator or repeat a text model call for a sibling vector race."""
    while True:
        remaining()
        projected = _project(ctx, changes)
        try:
            _publish(ctx, projected, job, run)
            return projected
        except OverviewProjectionChangedError as race:
            edit = changes["topics"][0]
            for part in ("basis", "metadata_basis", "topic"):
                edit[part][race.field] = race.value
            edit["basis"].pop("projection_key", None)


def _hot_progress(previous: dict, changes: dict, failures: list[dict], now: float) -> dict:
    """Update only published drafts while the final receipt is still outstanding.

    A sibling lane may still be preparing. Keep its groups, FIFO arrival and
    ownership, without extending a held key to an unrelated new target.
    """
    until = previous.get("until", now + s4_settings().hot_seconds)
    hot = registration(changes, failures, until, previous=previous, now=now)
    for group in previous.get("groups", ()):
        untouched = {
            did: item
            for did, item in group["drafts"].items()
            if did not in changes["draft_entries"]
        }
        if untouched:
            failure = dict(group["failure"])
            failure.setdefault("queued_at", previous.get("entered", now))
            hot["groups"].append({"failure": failure, "drafts": untouched})
    pending = [group["failure"] for group in hot["groups"]]
    hot["keys"] = targets(pending)
    # Rebuild after restoring sibling groups. A missing source timestamp
    # would send a moving waiter to the wrong side of an overwrite.
    hot["routes"] = routes(hot["groups"])
    # The final pass alone knows whether anything besides queued edits remains.
    hot["queue_only"] = False
    if pending:
        hot["entered"] = min(f["queued_at"] for f in pending)
    held = sorted(set(previous.get("held", ())).intersection(hot["keys"]))
    if held:
        hot.update(holder=previous.get("holder"), held=held)
    return hot


@contextmanager
def _progress(
    ctx: StepContext,
    changes: dict,
    job: AddJob | None,
    run: FormationRun | None,
    exclusive: bool = False,
):
    """Couple each publication or routing decision to its fenced replay boundary."""
    remaining()
    space = changes["space_id"]
    owner = run.owner if run else job.episode_id
    field = "formation_plan" if run else "topic_plan"
    with ctx.store.transaction() as cur:
        scope = lock_space(
            cur, space, owner, "formation_publish" if run else "publish", shared=not exclusive
        )
        lock_batch_jobs(cur, space, owner, changes)
        row = load_episode_header(cur, owner, lock=True)
        if not row or row["space_id"] != space:
            raise EpisodeFenceError("S4 owner no longer belongs to this Space")
        _fence(scope, row["accept_time"])
        plan = row["organize_result"].get(field) if run else row["topic_plan"]
        if plan:
            start_s4(plan, scope["commit_clock"].timestamp(), getattr(job, "stage_events", None))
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
        key = run.attachment["key"] if run else f"{owner}:{job.lease_token}"
        changes["write_owner"] = owner
        published = {}
        yield cur, plan, assignment, scoped, accepted, key, published
        # retry_job keeps fenced progress when the claim has a checkpoint,
        # even if no entry model has finished its first call yet.
        progress = {field: plan}
        if published:
            previous = row["organize_result"].get("s4_hot") or {}
            if previous.get("keys") or published["failures"]:
                progress["s4_hot"] = _hot_progress(
                    previous,
                    published["changes"],
                    published["failures"],
                    scope["commit_clock"].timestamp(),
                )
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


def _publish(
    ctx: StepContext,
    changes: dict,
    job: AddJob | None,
    run: FormationRun | None,
) -> list:
    return publish_with_fallback(
        changes, lambda exclusive: _publish_once(ctx, changes, job, run, exclusive)
    )


def _publish_once(ctx, changes, job, run, exclusive):
    events = []
    deferred = changes.pop("deferred_groups", None)
    with _progress(ctx, changes, job, run, exclusive) as (
        cur,
        plan,
        assignment,
        scoped,
        accepted,
        key,
        published,
    ):
        if assignment is not None:
            done = set(assignment.get("overview_fields", ()))
            done.add(changes["overview_field"])
            if len(done) < len(OVERVIEW_FIELDS):
                # Keep a newly reserved Topic private until both writes have succeeded.
                changes["publishing"] = []
        _, _, failures = _write_topics(cur, changes, scoped, accepted, key)
        if assignment is not None:
            if not changes.get("pending_overviews"):
                assignment["overview_fields"] = sorted(done)
                assignment["overview_done"] = done.issuperset(OVERVIEW_FIELDS)
                assignment.pop("metadata", None)
                assignment.pop("metadata_failed", None)
        else:
            events = observe(plan, changes, failures, ctx.clock().timestamp())
            failures = retryable(plan, failures)
            # If publication succeeds before its siblings, a crash at this
            # point must not settle blocked operations of the same draft.
            progress = changes
            pending = failures
            if deferred:
                progress = {"draft_entries": deepcopy(changes["draft_entries"])}
                # Publishing a Timeline, for example, cannot narrow the
                # Experience retry set to just its blocked operations.
                same_draft = []
                for group in deferred:
                    matching = {
                        did: item
                        for did, item in group["drafts"].items()
                        if did in changes["draft_entries"]
                    }
                    if matching:
                        same_draft.append({**group, "drafts": matching})
                carry_deferred(progress, same_draft)
                pending = [*failures, *progress.get("deferred_failures", ())]
            published.update(changes=progress, failures=pending)
            _mark_committed(
                plan,
                {d["draft_id"] for d in _failed_drafts(progress, pending)},
                progress["draft_entries"],
                {eid for f in pending for eid in f["entry_ids"]},
                {eid for f in pending for eid in f.get("required", [])},
                only_written=True,
                failures=pending,
            )
    emit(events)
    return failures


def _route(ctx, changes, job, run, plan):
    """Save the selected copies before starting a merge, even if embedding is slow."""
    scores = changes.pop("route_scores")
    tid = changes["topics"][0]["topic"]["id"]
    with _progress(ctx, changes, job, run) as (_, saved, *_):
        ready = record_scores(saved, tid, scores)
        if ready:
            _plan_view(saved)
    # Copy only routing decisions. Hot-key deferrals stay local to this attempt.
    if ready:
        for key in ("entry_routes", "timeline_routes", "pending_routes"):
            if key in saved:
                plan[key] = saved[key]
            else:
                plan.pop(key, None)
        plan["assignments"] = routed_assignments(plan)
        plan["warnings"].extend(saved["warnings"])
    return ready


def prepare_entries(
    ctx: StepContext,
    plan: dict,
    *,
    job: AddJob | None = None,
    run: FormationRun | None = None,
    deferred: list | None = None,
) -> dict:
    """Publish each overview and entry type independently under one S4 claim.

    Intermediate transactions persist only their own progress. The final writer
    handles receipts, cleanup and retry accounting, including hot-key deferrals.
    """
    if plan.get("attachment") and (run or getattr(job, "lease_token", None)):
        result = _publish_entries(ctx, plan, job, run, deferred)
    else:
        result = _finish(ctx, plan)
    if deferred:
        carry_deferred(result, deferred)
    return result


def _finish(ctx: StepContext, plan: dict) -> dict:
    """Re-read published entries for the receipt, or prepare an unfiled Episode in one pass."""
    if plan["assignments"] or plan.get("staging_episode"):
        plan = refresh_topic_plan(ctx.store, plan, embedder=ctx.embedder)
    if plan["assignments"]:
        plan = attach_metadata(ctx.hub, plan)
    return _merge_entries(ctx, plan)


def _publish_entries(
    ctx: StepContext,
    plan: dict,
    job: AddJob | None,
    run: FormationRun | None,
    deferred: list | None,
) -> dict:
    kinds = enabled_entry_types() & {d["kind"] for d in _drafts(plan) if not d.get("committed")}
    requested = [
        (a, field)
        for a in plan["assignments"]
        if not a.get("overview_done")
        for field in OVERVIEW_FIELDS
        if field not in a.get("overview_fields", ())
    ]
    headers, waiting = [], []
    if requested:
        ready = _claim_overviews(ctx, plan, job, run)
        for assignment, field in requested:
            tid = assignment["topic"]["id"]
            if field in ready.get(tid, ()):
                headers.append((assignment, field))
            else:
                waiting.append((tid, field))
        logger.info(
            "s4_overview space_id=%s episode_id=%s ready=%s waiting=%s",
            plan["space_id"],
            plan["attachment"]["owner"],
            ready,
            waiting,
        )
    if headers:
        ids = sorted({a["topic"]["id"] for a, _ in headers})
        with ctx.store.transaction(readonly=True) as cur:
            snapshots = _snapshots(cur, plan["space_id"], ids)
        if snapshots.keys() != set(ids):
            raise EpisodeFenceError("Missing assigned Topic")
    failures, written, model_failures = [], dict(plan.get("decision_skips", {})), []
    pending, stale = set(), []
    invalid = False
    error = None
    workers = max(1, len(kinds) + min(4, len(headers)))
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="s4-entry") as pool:
        futures = {}

        def submit_entries(selected):
            for kind in kinds:
                if any(
                    d["kind"] == kind and d["draft_id"] in selected and not d.get("committed")
                    for d in _drafts(plan)
                ):
                    args = (kind, selected)
                    future = pool.submit(copy_context().run, _prepare, ctx, deepcopy(plan), *args)
                    futures[future] = args

        direct = {d["draft_id"] for d in _drafts(plan)} - set(plan.get("pending_routes", ()))
        submit_entries(direct)
        for assignment, field in headers:
            # Every field sees the committed snapshot from after its own FIFO admission.
            group = {**assignment, "topic": snapshots[assignment["topic"]["id"]]}
            local = deepcopy(
                {**plan, "assignments": [group], "warnings": [], "overview_field": field}
            )
            futures[pool.submit(copy_context().run, _overview, ctx, local)] = None
        while futures:
            done, _ = wait(futures, return_when=FIRST_COMPLETED)
            for future in done:
                args = futures.pop(future)
                try:
                    changes = future.result()
                    if "route_scores" in changes:
                        ready = _route(ctx, changes, job, run, plan)
                        if ready:
                            submit_entries(ready)
                    if changes.get("overview_only"):
                        if args is None:
                            projected = pool.submit(
                                copy_context().run, _publish_field, ctx, changes, job, run
                            )
                            futures[projected] = "published"
                            continue
                        pending.update(changes.get("pending_overviews", []))
                        if changes["topics"][0].get("metadata_failed"):
                            invalid = True
                        else:
                            stale.extend(
                                f"{tid}:{changes['overview_field']}"
                                for tid in changes.get("pending_overviews", ())
                            )
                    else:
                        if changes.get("model_failures"):
                            model_failures.extend(changes["model_failures"])
                        elif changes["draft_entries"]:
                            try:
                                changes["deferred_groups"] = deferred
                                failures.extend(_publish(ctx, changes, job, run))
                            except ProjectionConflictError:
                                # Rebuild once on the sibling's vector model without
                                # blocking publication of any other ready result.
                                if args is None:
                                    raise
                                retry = pool.submit(
                                    copy_context().run, _prepare, ctx, deepcopy(plan), *args
                                )
                                futures[retry] = None
                                continue
                        written.update(changes["draft_entries"])
                    plan["warnings"].extend(changes["warnings"])
                except Exception as exc:
                    # Still publish independent siblings before handing back a failed claim.
                    error = error or exc
    if error:
        raise error
    if plan.get("pending_routes") and not waiting and not invalid:
        raise EpisodeFenceError("Cannot finalize drafts with unresolved destinations")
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
    result = _finish(ctx, plan)
    queued = {tid for tid, _ in waiting}
    result["pending_overviews"] = sorted(pending | queued)
    result["waiting_overviews"] = sorted(queued)
    result["stale_overviews"] = stale
    result["metadata_failed"] = invalid
    result["draft_entries"].update(written)
    result["early_failures"] = failures
    result["conflict_accounted"] = True
    result["model_failures"] = model_failures
    return result
