"""Stage 3 durably assigns Episodes before S4 merges their Entries.

`attach_plan` writes in the caller's transaction: S3's stage transaction for an Episode's own
plan (the queue's lease fences it), or a transaction of its own for a quiet Space's Formation
(`attach_formation`)."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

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
from .add_layout import current_schema, load_topics, mark_topics, topic_create
from .add_merge import VersionConflictError
from .add_store import PostgresAddStore, json_value, load_episode, read_space
from .config import all_decisions, experience_topic_mode
from .entry_recall import recall_entries


def _retain_bound_assignments(cur: Any, plan: dict) -> list[dict]:
    """Keep only Episodes that still belong to the original Topic after deletion."""
    assignments = plan["assignments"]
    episode_ids = [ep["id"] for group in assignments for ep in group["episodes"]]
    # Only Topics that still exist count: another storage client may have deleted a Topic
    # without trimming the Episode's array, and an assignment aimed at it is already gone.
    cur.execute(
        """SELECT e.id, ARRAY(SELECT t.id FROM topics t
                              WHERE t.id = ANY(e.topic_ids) AND t.space_id = e.space_id) AS topic_ids
           FROM episodes e
           JOIN add_jobs j ON j.episode_id=e.id
           JOIN spaces s ON s.id=e.space_id
           WHERE e.space_id=%s AND e.id=ANY(%s)
             AND (s.clear_time IS NULL OR s.clear_time < j.accept_time)""",
        (plan["space_id"], episode_ids),
    )
    bound = {row["id"]: list(row["topic_ids"] or []) for row in cur.fetchall()}
    surviving = []
    for assignment in assignments:
        target = assignment["topic"]["id"]
        episodes = [ep for ep in assignment["episodes"] if target in bound.get(ep["id"], [])]
        if episodes:
            surviving.append({**assignment, "episodes": episodes})
    return surviving


def reconcile_formation_plans(cur: Any, space_id: str) -> list[dict]:
    """Retire invalid work under the caller's Space lock, preserving other jobs and receipts."""
    cur.execute(
        """SELECT episode_id, organize_result->'formation_plan' AS plan FROM add_jobs
           WHERE space_id=%s AND organize_result ? 'formation_plan'
           ORDER BY episode_id FOR UPDATE""",
        (space_id,),
    )
    pending = []
    for row in cur.fetchall():
        plan = row["plan"]
        kept = _retain_bound_assignments(cur, plan)
        if kept != plan["assignments"]:
            targets = {a["topic"]["id"] for a in kept}
            episodes = {ep["id"] for a in kept for ep in a["episodes"]}
            plan["assignments"] = kept
            plan["staged_updates"] = [
                u
                for u in plan["staged_updates"]
                if not u.get("topic_id") or u["episode_id"] in episodes
            ]
            batch = plan["attachment"]
            batch["created_topic_ids"] = [
                tid for tid in batch["created_topic_ids"] if tid in targets
            ]
            cur.execute(
                """UPDATE add_jobs SET organize_result=(organize_result - 'formation_plan') || %s::jsonb
                   WHERE episode_id=%s AND space_id=%s
                     AND organize_result->'formation_plan'->'attachment'->>'key'=%s""",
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


def pending_formation_plans(store: PostgresAddStore, space_id: str | None = None) -> list[dict]:
    """Discover detached work, including invalidated targets deleted by other storage clients."""
    if space_id is None:
        with store.transaction(readonly=True) as cur:
            cur.execute("""SELECT DISTINCT space_id FROM add_jobs
                           WHERE organize_result ? 'formation_plan' ORDER BY space_id""")
            spaces = [row["space_id"] for row in cur.fetchall()]
        return [plan for space in spaces for plan in pending_formation_plans(store, space)]
    with store.transaction() as cur:
        cur.execute(
            """SELECT id FROM spaces WHERE id=%s AND EXISTS(
                   SELECT 1 FROM add_jobs WHERE space_id=%s AND organize_result ? 'formation_plan')
               FOR UPDATE""",
            (space_id, space_id),
        )
        return reconcile_formation_plans(cur, space_id) if cur.fetchone() else []


def _snapshots(cur: Any, space: str, ids: list[str]) -> dict:
    rows = load_topics(cur, "t.space_id = %s AND t.id = ANY(%s::text[])", (space, ids))
    return {row["id"]: jsonable({k: v for k, v in row.items() if k != "embedding"}) for row in rows}


def refresh_topic_plan(store: PostgresAddStore, plan: dict, *, embedder: Any | None = None) -> dict:
    """Reload the Entry baseline while keeping every Episode's durable Topic assignment.

    Also recalls, for each decision or experience draft, the entries of the whole Space that
    may be the same rule or lesson (`entry_recall`): the plan carries them as
    `assignment["recall"]` (draft id -> entry ids) and the Topics they live in as
    `recall_topics`, so S4 can revise an entry that belongs to another Topic.
    """
    out = deepcopy(plan)
    ids = [assignment["topic"]["id"] for assignment in out["assignments"]]
    queries = _recall_queries(out)
    vectors: dict[str, list[float]] = {}
    if embedder is not None and queries:
        # Embedding is a model call: do it before the read transaction is opened.
        vectors = dict(zip(queries, embedder(list(queries.values())), strict=False))
    with store.transaction(readonly=True) as cur:
        fresh = _snapshots(cur, out["space_id"], ids)
        if fresh.keys() != set(ids):
            raise EpisodeFenceError("An attached Topic no longer exists in this Space")
        _attach_recall(cur, out, fresh, queries, vectors)
    for assignment in out["assignments"]:
        assignment["topic"] = fresh[assignment["topic"]["id"]]
    return out


def _needs_recall(kind: str | None) -> bool:
    return kind == "experience" or (kind == "decision" and not all_decisions())


def _recall_queries(plan: dict) -> dict[str, str]:
    """The text one recall query sends per draft: its content and quote, spaces collapsed."""
    queries = {}
    for assignment in plan["assignments"]:
        for episode in assignment["episodes"]:
            for draft in episode.get("drafts") or []:
                if draft.get("committed") or draft.get("retry_entry_ids"):
                    continue
                if _needs_recall(draft.get("kind")):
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
                    assigned.setdefault(draft["draft_id"], []).append(assignment["topic"]["id"])
    if assigned:
        plan["experience_mode"] = experience_topic_mode()
    processed = set()
    for assignment in plan["assignments"]:
        assignment.pop("recall", None)
        topic_id = assignment["topic"]["id"]
        recalled: dict[str, list[str]] = {}
        for episode in assignment["episodes"]:
            # An Episode may be filed under several Topics; its entries live under all of them.
            scope = list(dict.fromkeys([topic_id, *(episode.get("topic_ids") or [])]))
            for draft in episode.get("drafts") or []:
                if not _needs_recall(draft.get("kind")):
                    continue
                did = draft["draft_id"]
                if draft.get("committed") or did in processed:
                    continue
                if draft["kind"] == "experience":
                    processed.add(did)
                    if retry_ids := draft.get("retry_entry_ids"):
                        # A changed rank must not orphan a failed cross-Topic update.
                        cur.execute(
                            f"""SELECT id, topic_ids FROM {schema}.project_entries
                                 WHERE space_id = %s AND entry_type = 'experience'
                                   AND status = 0 AND id = ANY(%s::text[])""",
                            (space, retry_ids),
                        )
                        rows = cur.fetchall()
                    else:
                        groups = (
                            ["assigned", "other"]
                            if plan["experience_mode"] == "recall"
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
                else:
                    rows = recall_entries(
                        cur,
                        schema=schema,
                        space_id=space,
                        draft=draft,
                        topic_ids=scope,
                        episode=episode,
                        query_vector=vectors.get(did),
                    )
                recalled[draft["draft_id"]] = [row["id"] for row in rows]
                homes.update(topic for row in rows for topic in row["topic_ids"])
        if recalled:
            assignment["recall"] = recalled
    others = sorted(homes - set(fresh))
    plan["recall_topics"] = _snapshots(cur, space, others) if others else {}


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
                raise VersionConflictError("Episode drafts or Topic assignment changed")
        if topic.get("version") is None:
            starts = [episodes[eid]["first_chat_time"] for eid in eids]
            ends = [episodes[eid]["last_chat_time"] for eid in eids]
            creates.append(
                (
                    topic["id"],
                    topic_create(
                        {
                            "topic_name": topic["topic_name"],
                            "create_time": min(starts),
                            "update_time": max(ends),
                        }
                    ),
                )
            )
        else:
            ids[topic["id"]] = topic["id"]

    # Only the target's presence is checked, not topics.version: other Episodes' S4 commits
    # (entries, sources, a rewritten summary) do not invalidate an assignment.
    fresh = _snapshots(cur, space, list(ids))
    for assignment in plan["assignments"]:
        basis = assignment["topic"]
        if basis["id"] in ids and basis["id"] not in fresh:
            raise VersionConflictError("Attachment target no longer in scope")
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
            cur.execute(
                """UPDATE episodes SET topic_ids = ARRAY(SELECT DISTINCT unnest(topic_ids || %s::text[]))
                   WHERE id = ANY(%s)""",
                ([tid], owned),
            )
    snapshots = _snapshots(cur, space, list(ids.values()))
    for assignment in plan["assignments"]:
        assignment["topic"] = snapshots[ids[assignment["topic"]["id"]]]
    for update in plan["staged_updates"]:
        if update.get("topic_id"):
            update["topic_id"] = ids[update["topic_id"]]


def _plan_view(plan: dict) -> None:
    """The reviewed `topic_plan` view: each group's destination and the Topic headers S3
    generated, next to the assignments S4 replays."""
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


def attach_plan(cur: Any, plan: dict, *, carrier_id: str | None = None) -> dict:
    """Persist Episode ownership and the replayable Entry plan (with the Topic summaries and
    descriptions S3 generated) in the caller's transaction (a dictionary cursor).

    With `carrier_id` the plan is that Episode's own (S3): the caller holds its job's lease.
    Without it the plan is a quiet Space's Formation, owned by its first assigned Episode."""
    if not plan["assignments"]:
        return plan
    if plan["episode_id"] != carrier_id:
        raise EpisodeFenceError("Attachment carrier differs from the organizing Episode")
    out = deepcopy(plan)
    space = plan["space_id"]
    formation = plan["formation"]
    owner = carrier_id or plan["assignments"][0]["episodes"][0]["id"]
    scope = read_space(cur, space, lock=True)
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
        key = f"formation:{space}:{formation['version']}"
        existing = current["organize_result"].get("formation_plan")
        if existing and existing["attachment"]["key"] == key:
            return existing
    if formation and scope["formation_version"] != formation["version"]:
        raise VersionConflictError("Default Topic Formation changed before assignment")
    snapshot = out.get("snapshot") or {}
    if (
        snapshot.get("formation_version") is not None
        and scope["formation_version"] != snapshot["formation_version"]
    ):
        # Formation moved the Space on while S3 read and classified the Episode.
        raise VersionConflictError("A Formation changed after this plan read the Space")
    episodes = _staged_episodes(cur, out, current if carrier_id else None)
    for ep in episodes.values():
        _fence(scope, ep["accept_time"])
        _assert_witnesses(cur, ep)
    ids, created = _attach_topics(cur, out, episodes)
    _bind(cur, out, ids, created, carrier_id)
    out["attachment"] = {"key": key, "owner": owner, "created_topic_ids": created}
    _plan_view(out)
    if formation:
        _write_staged_updates(
            cur, out, episodes, {v: v for v in ids.values()}, now, skip=carrier_id
        )
        _advance_formation(cur, space, now)
    field = "topic_plan" if carrier_id else "formation_plan"
    cur.execute(
        """UPDATE add_jobs SET organize_result = organize_result || %s::jsonb
           WHERE episode_id = %s""",
        (json_value({field: out}), owner),
    )
    return out


def attach_formation(store: PostgresAddStore, plan: dict) -> dict:
    """attach_plan for a quiet Space's Formation, in a transaction of its own."""
    with store.transaction() as cur:
        return attach_plan(cur, plan)
