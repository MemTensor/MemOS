"""Persist S3 assignments and unfiled plans before S4 merges their Entries.

`attach_plan` writes in the caller's transaction: S3's stage transaction for an Episode's own
plan (the queue's lease fences it), or a transaction of its own for a quiet Space's Formation
(`attach_formation`)."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import TopicChangeSet
from memos.project_dbs.postgres_writer import write_change_set

from .add_commit import (
    EpisodeFenceError,
    _advance_formation,
    _assert_witnesses,
    _check_scope,
    _fence,
    _staged_episodes,
    _write_staged_updates,
)
from .add_extraction import jsonable
from .add_layout import current_schema, load_space_topics, mark_topics, topic_create
from .add_merge import StaleSnapshot
from .add_store import PostgresAddStore, json_value, load_episode, lock_batch_jobs, read_space
from .config import enabled_entry_types, experience_topic_mode
from .entry_checkpoint import digest
from .entry_recall import recall_entries
from .entry_routing import entry_candidates, retain_pending_routes, routed_assignments
from .experience_scope import retry_candidates


def _retain_bound_assignments(cur: Any, plan: dict) -> list[dict]:
    """Keep only Episodes that still belong to the original Topic after deletion."""
    assignments = plan["assignments"]
    episode_ids = [ep["id"] for group in assignments for ep in group["episodes"]]
    # Only Topics that still exist count: another storage client may have deleted a Topic
    # without trimming the Episode's array, and an assignment aimed at it is already gone.
    cur.execute(sql.BOUND_ASSIGNMENTS, (plan["space_id"], episode_ids))
    bound = {row["id"]: list(row["topic_ids"] or []) for row in cur.fetchall()}
    surviving = []
    for assignment in assignments:
        target = assignment["topic"]["id"]
        episodes = [ep for ep in assignment["episodes"] if target in bound.get(ep["id"], [])]
        if episodes:
            surviving.append({**assignment, "episodes": episodes})
    return surviving


def reconcile_formation_plans(
    cur: Any, space_id: str, owners: list[str] | None = None
) -> list[dict]:
    """Retire invalid work. During deletion only revisit owners locked before the Topics."""
    cur.execute(sql.FORMATION_PLANS, (space_id, owners, owners))
    pending = []
    for row in cur.fetchall():
        plan = row["plan"]
        kept = _retain_bound_assignments(cur, plan)
        if kept != plan["assignments"]:
            targets = {a["topic"]["id"] for a in kept}
            destinations = {}
            for assignment in kept:
                for ep in assignment["episodes"]:
                    destinations.setdefault(ep["id"], assignment["topic"]["id"])
            plan["assignments"] = kept
            plan["staged_updates"] = [
                {**u, "topic_id": destinations[u["episode_id"]]} if u.get("topic_id") else u
                for u in plan["staged_updates"]
                if not u.get("topic_id") or u["episode_id"] in destinations
            ]
            retain_pending_routes(plan)
            _plan_view(plan)
            batch = plan["attachment"]
            batch["created_topic_ids"] = [
                tid for tid in batch["created_topic_ids"] if tid in targets
            ]
            cur.execute(
                sql.RECONCILE_PLAN,
                (
                    json_value({"formation_plan": plan} if kept else {}),
                    row["episode_id"],
                    space_id,
                    batch["key"],
                ),
            )
        if kept:
            pending.append(plan)
    return pending


def pending_formation_spaces(store: PostgresAddStore) -> list[str]:
    """Discover work without reconciling plans outside the Formation session."""
    with store.transaction(readonly=True) as cur:
        cur.execute(sql.FORMATION_SPACES)
        return [row["space_id"] for row in cur.fetchall()]


def pending_formation_plans(store: PostgresAddStore, space_id: str | None = None) -> list[dict]:
    """Discover detached work, including invalidated targets deleted by other storage clients."""
    if space_id is None:
        spaces = pending_formation_spaces(store)
        return [plan for space in spaces for plan in pending_formation_plans(store, space)]
    with store.transaction() as cur:
        cur.execute(sql.HAS_FORMATION_PLAN, (space_id, space_id))
        return reconcile_formation_plans(cur, space_id) if cur.fetchone() else []


def _snapshots(cur: Any, space: str, ids: list[str]) -> dict:
    rows = load_space_topics(cur, space, ids)
    return {row["id"]: jsonable({k: v for k, v in row.items() if k != "embedding"}) for row in rows}


def refresh_topic_plan(store: PostgresAddStore, plan: dict, *, embedder: Any | None = None) -> dict:
    """Reload the Entry baseline while keeping every Episode's durable Topic assignment.

    Also recalls, for each experience draft, potentially related lessons in the Space (`entry_recall`): the plan carries them as
    `assignment["recall"]` (draft id -> entry ids) and the Topics they live in as
    `recall_topics`, so S4 can revise an entry that belongs to another Topic.
    """
    out = deepcopy(plan)
    out["assignments"] = routed_assignments(out)
    ids = [assignment["topic"]["id"] for assignment in out["assignments"]]
    # The temporary group participates in Space recall, never in Topic loading or binding.
    staged = out.get("staging_episode")
    if staged:
        out["assignments"] = [{"topic": {"id": None}, "episodes": [staged]}]
    queries = _recall_queries(out)
    vectors: dict[str, list[float]] = {}
    if embedder is not None and queries:
        # Embedding is a model call: do it before the read transaction is opened.
        vectors = dict(zip(queries, embedder(list(queries.values())), strict=False))
    with store.transaction(readonly=True) as cur:
        cur.execute(sql.REPEATABLE_READ)
        fresh = _snapshots(cur, out["space_id"], ids)
        if fresh.keys() != set(ids):
            raise EpisodeFenceError("An attached Topic no longer exists in this Space")
        _attach_recall(cur, out, fresh, queries, vectors)
    if staged:
        out["staging_recall"] = out["assignments"].pop().get("recall", {})
    for assignment in out["assignments"]:
        assignment["topic"] = fresh[assignment["topic"]["id"]]
    return out


def _recall_queries(plan: dict) -> dict[str, str]:
    """The text one recall query sends per draft: its content and quote, spaces collapsed."""
    queries = {}
    for assignment in plan["assignments"]:
        for episode in assignment["episodes"]:
            for draft in episode.get("drafts") or []:
                if draft.get("committed") or draft.get("retry_entry_ids"):
                    continue
                if draft.get("kind") == "experience":
                    text = " ".join(
                        part for part in (draft.get("content"), draft.get("quote")) if part
                    )
                    if text.strip():
                        queries[draft["draft_id"]] = text
    return queries


def _attach_recall(
    cur: Any, plan: dict, fresh: dict, queries: dict[str, str], vectors: dict[str, list]
) -> None:
    """Recall each draft's candidates and load the Topics those entries live in."""
    schema = current_schema(cur)
    space = plan["space_id"]
    homes = set()
    assigned: dict[str, list[str]] = {}
    for assignment in plan["assignments"]:
        for episode in assignment["episodes"]:
            for draft in episode.get("drafts") or []:
                if draft["kind"] == "experience" and not draft.get("committed"):
                    targets = assigned.setdefault(draft["draft_id"], [])
                    if tid := assignment["topic"]["id"]:
                        targets.append(tid)
    if assigned:
        plan["experience_mode"] = experience_topic_mode()
    processed = set()
    for assignment in plan["assignments"]:
        assignment.pop("recall", None)
        recalled: dict[str, list[str]] = {}
        for episode in assignment["episodes"]:
            for draft in episode.get("drafts") or []:
                if draft.get("kind") != "experience":
                    continue
                did = draft["draft_id"]
                if draft.get("committed") or did in processed:
                    continue
                processed.add(did)
                if draft.get("retry_entry_ids"):
                    # A changed rank must not orphan a failed cross-Topic update.
                    cur.execute(
                        sql.retry_experiences(schema),
                        (space, retry_candidates(draft)),
                    )
                    rows = cur.fetchall()
                else:
                    groups = (
                        ["assigned", "other"]
                        if assigned[did] and plan["experience_mode"] == "recall"
                        else ["other"]
                    )
                    rows = [
                        row
                        for group in groups
                        for row in recall_entries(
                            cur,
                            schema=schema,
                            space_id=space,
                            draft=draft,
                            topic_ids=assigned[did],
                            episode=episode,
                            query_vector=vectors.get(did),
                            experience_scope=group,
                        )
                    ]
                recalled[draft["draft_id"]] = [row["id"] for row in rows]
                homes.update(topic for row in rows for topic in row["topic_ids"])
        if recalled:
            assignment["recall"] = recalled
    others = sorted(homes - set(fresh))
    plan["recall_topics"] = _snapshots(cur, space, others) if others else {}
    # Shared cards can also belong to a Topic outside the recalled set. Only load
    # their headers for model context. This must never grant another write owner.
    plan.pop("topic_context", None)
    if assigned:
        from .topic_context import topic_headers

        snapshots = {**fresh, **plan["recall_topics"]}
        missing = {
            tid
            for topic in snapshots.values()
            for item in topic.get("experiences", ())
            for tid in item.get("topic_ids") or ()
            if tid not in snapshots
        }
        if missing:
            plan["topic_context"] = topic_headers(cur, space, missing)


def _attach_topics(cur: Any, plan: dict, episodes: dict) -> tuple[dict, list[str]]:
    """Validate every assignment and allocate any new Topic ids in the same transaction."""
    space = plan["space_id"]
    ids, creates, bound = {}, [], set()
    for assignment in plan["assignments"]:
        topic = assignment["topic"]
        batch = assignment["episodes"]
        eids = [ep["id"] for ep in batch]
        if any(eid not in episodes for eid in eids) or len(set(eids)) != len(eids):
            raise EpisodeFenceError("Episode is outside the assignment or is assigned twice")
        # One Episode may hang under several Topics, but not twice under the same one.
        if any((topic["id"], eid) in bound for eid in eids):
            raise EpisodeFenceError("Episode is assigned to the same Topic twice")
        bound.update((topic["id"], eid) for eid in eids)
        _check_scope({"topic": topic, "episode_ids": eids}, space)
        for ep in batch:
            if ep["drafts"] != episodes[ep["id"]]["drafts"] or episodes[ep["id"]]["topic_ids"]:
                raise StaleSnapshot("Episode drafts or Topic assignment changed")
        if topic.get("version") is None:
            starts = [episodes[eid]["first_chat_time"] for eid in eids]
            ends = [episodes[eid]["last_chat_time"] for eid in eids]
            creates.append(
                (
                    topic["id"],
                    topic_create(
                        {
                            "topic_name": topic["topic_name"],
                            "first_chat_time": min(starts),
                            "last_chat_time": max(ends),
                        }
                    ),
                )
            )
        else:
            ids[topic["id"]] = topic["id"]

    # Only the target's presence is checked, not topics.version: other Episodes' S4 commits
    # (entries, sources, a rewritten summary) do not invalidate an assignment.
    if ids:
        cur.execute(sql.BOUND_TOPICS, (space, list(ids)))
        if {row["id"] for row in cur.fetchall()} != set(ids):
            raise StaleSnapshot("Attachment target no longer in scope")
    if creates:
        change = TopicChangeSet(
            space_id=space,
            accept_time=min(ep["accept_time"] for ep in episodes.values()),
            creates=[value for _, value in creates],
        )
        results = write_change_set(cur, change, schema=current_schema(cur))
        ids.update({key: row.topic_id for (key, _), row in zip(creates, results, strict=True)})
    return ids, [ids[key] for key, _ in creates]


def _bind(cur: Any, plan: dict, ids: dict, created: list[str], carrier_id: str | None) -> None:
    space = plan["space_id"]
    for assignment in plan["assignments"]:
        basis = assignment["topic"]
        tid = ids[basis["id"]]
        eids = [ep["id"] for ep in assignment["episodes"]]
        if tid in created:
            mark_topics(
                cur,
                [tid],
                {"created_by_episode_id": eids[0], "deliverable": basis.get("deliverable")},
                committed=False,
            )
        # Only the carrier takes its Topic here; Episodes a Formation moved stay staged until
        # the carrier's S4 commits the entries (then their receipts are written too).
        owned = [eid for eid in eids if carrier_id is None or eid == carrier_id]
        if owned:
            cur.execute(sql.BIND_EPISODES, ([tid], owned))
    snapshots = _snapshots(cur, space, list(ids.values()))
    for assignment in plan["assignments"]:
        assignment["topic"] = snapshots[ids[assignment["topic"]["id"]]]
    for update in plan["staged_updates"]:
        if update.get("topic_id"):
            update["topic_id"] = ids[update["topic_id"]]


def _plan_view(plan: dict) -> None:
    """Expose the current destinations and any cached pre-upgrade headers."""
    created = set((plan.get("attachment") or {}).get("created_topic_ids") or [])
    groups: list[dict] = []
    updates: dict[str, dict] = {}
    for assignment in plan["assignments"]:
        topic = assignment["topic"]
        topic_id = topic["id"]
        episodes = assignment["episodes"]
        groups.append(
            {
                "topic_id": topic_id,
                "topic_name": topic.get("topic_name"),
                "created": topic_id in created,
                "episode_ids": [ep["id"] for ep in episodes],
                "drafts": [
                    {"episode_id": ep["id"], "draft_id": draft.get("draft_id")}
                    for ep in episodes
                    for draft in ep.get("drafts") or []
                ],
            }
        )
        if metadata := assignment.get("metadata"):
            updates[topic_id] = {
                "topic_summary": metadata.get("topic_summary"),
                "topic_description": metadata.get("topic_description"),
            }
    plan["groups"] = groups
    plan["topic_updates"] = updates


def attach_plan(
    cur: Any, plan: dict, *, carrier_id: str | None = None, planning: tuple[str, str] | None = None
) -> dict:
    """Persist ownership and all unresolved candidates in the caller's transaction.

    With `carrier_id` the plan is that Episode's own (S3): the caller holds its job's lease.
    Without it the plan is a quiet Space's Formation, owned by its first assigned Episode."""
    if not plan["assignments"] and not plan.get("staging_episode"):
        return plan
    if plan["episode_id"] != carrier_id:
        raise EpisodeFenceError("Attachment carrier differs from the organizing Episode")
    out = deepcopy(plan)
    space = plan["space_id"]
    formation = plan["formation"]
    owner = carrier_id or plan["assignments"][0]["episodes"][0]["id"]
    scope = read_space(cur, space, lock=True, shared=True)
    if not carrier_id:
        lock_batch_jobs(cur, space, planning[0] if planning else owner, plan)
    current = load_episode(cur, owner, lock=True)
    if current is None or current["space_id"] != space:
        raise EpisodeFenceError("Attachment owner no longer exists in the Space")
    _fence(scope, current["accept_time"])
    now = scope["commit_clock"]
    if carrier_id:
        if existing := current["topic_plan"]:
            return existing
        key = f"episode:{owner}"
    else:
        # Identify the exact staged work for idempotent retries. Each row includes
        # its expected timestamp, so a later attempt has a distinct receipt.
        key = f"formation:{space}:{digest(plan['staged_updates'])}"
        existing = current["organize_result"].get("formation_plan")
        if existing and existing["attachment"]["key"] == key:
            return existing
    episodes = _staged_episodes(cur, out, current if carrier_id else None)
    for ep in episodes.values():
        _fence(scope, ep["accept_time"])
        _assert_witnesses(cur, ep)
    staged = out.get("staging_episode")
    if not staged:
        ids, created = _attach_topics(cur, out, episodes)
    # Register under the same Topic locks as the overview claim. Sample after any
    # wait so a late attachment cannot jump ahead of a previously committed head.
    cur.execute(sql.CURRENT_TIME)
    out["s4_started_at"] = cur.fetchone()["current_time"].timestamp()
    if staged:
        if out["assignments"] or staged["id"] != carrier_id or staged["space_id"] != space:
            raise EpisodeFenceError("Invalid unfiled Episode plan")
        if current["drafts"] != staged["drafts"] or current["topic_ids"]:
            raise StaleSnapshot("Episode drafts or Topic assignment changed")
        cur.execute(sql.MERGE_ORGANIZE_RESULT, (json_value({"topic_plan": out}), owner))
        return out
    # Do not let the legacy fallback choose a destination before S4 has scores.
    candidates = entry_candidates(out["assignments"], enabled_entry_types())
    unresolved = (
        candidates.keys()
        - out.get("entry_routes", {}).keys()
        - out.get("timeline_routes", {}).keys()
    )
    if unresolved:
        out["pending_routes"] = sorted(unresolved)
    out["assignments"] = routed_assignments(out)
    for field in ("timeline_routes", "entry_routes"):
        if field in out:
            out[field] = {did: [ids[t] for t in targets] for did, targets in out[field].items()}
    _bind(cur, out, ids, created, carrier_id)
    out["attachment"] = {"key": key, "owner": owner, "created_topic_ids": created}
    _plan_view(out)
    if formation:
        # A wait for another Job or Topic may outlive the planning lease.
        # Check immediately before replacing the staged state (including its token).
        if planning:
            cur.execute(sql.PLANNING_HELD, (planning[0], space, planning[1]))
            if not cur.fetchone():
                raise StaleSnapshot("Formation planning lost ownership")
        _write_staged_updates(
            cur, out, episodes, {v: v for v in ids.values()}, now, skip=carrier_id
        )
        _advance_formation(cur, space, now)
    field = "topic_plan" if carrier_id else "formation_plan"
    cur.execute(sql.MERGE_ORGANIZE_RESULT, (json_value({field: out}), owner))
    return out


def attach_formation(store: PostgresAddStore, plan: dict) -> dict:
    """attach_plan for a quiet Space's Formation, in a transaction of its own."""
    with store.transaction() as cur:
        return attach_plan(cur, plan)
