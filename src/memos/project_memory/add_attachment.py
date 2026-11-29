"""Stage 3 durably assigns Episodes before independent metadata and Entry processing."""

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
    _domain_ids,
    _fence,
    _staged_episodes,
    _write_staged_updates,
)
from .add_extraction import jsonable
from .add_layout import current_schema, load_topics, mark_topics, topic_create
from .add_merge import VersionConflictError
from .add_publish import publish_topics, sync_space
from .add_store import PostgresAddStore, json_value, load_episode, read_space
from .types import time_key


def pending_formation_plans(store: PostgresAddStore, space_id: str | None = None) -> list[dict]:
    """Detached Formation work on already-staged jobs, including after a process restart."""
    with store.transaction(readonly=True) as cur:
        cur.execute(
            """SELECT organize_result->'formation_plan' AS plan FROM add_jobs
               WHERE organize_result ? 'formation_plan' AND (%s::text IS NULL OR space_id = %s)
               ORDER BY space_id, episode_id""",
            (space_id, space_id),
        )
        return [row["plan"] for row in cur.fetchall()]


def _snapshots(cur: Any, space: str, ids: list[str]) -> dict:
    rows = load_topics(cur, "t.space_id = %s AND t.id = ANY(%s::text[])", (space, ids))
    return {row["id"]: jsonable({k: v for k, v in row.items() if k != "embedding"}) for row in rows}


def refresh_attached_plan(store: PostgresAddStore, plan: dict) -> dict:
    """Reload the Entry baseline while keeping every Episode's durable Topic assignment."""
    out = deepcopy(plan)
    ids = [assignment["topic"]["id"] for assignment in out["assignments"]]
    with store.transaction(readonly=True) as cur:
        fresh = _snapshots(cur, out["space_id"], ids)
    if fresh.keys() != set(ids):
        raise EpisodeFenceError("An attached Topic no longer exists in this Space")
    for assignment in out["assignments"]:
        assignment["topic"] = fresh[assignment["topic"]["id"]]
    return out


def _attach_topics(cur: Any, plan: dict, episodes: dict) -> tuple[dict, list[str]]:
    """Validate every assignment and allocate any new Topic ids in the same transaction."""
    space = plan["space_id"]
    domains = _domain_ids(cur, space)
    ids, creates, seen = {}, [], set()
    for assignment in plan["assignments"]:
        topic = assignment["topic"]
        batch = assignment["episodes"]
        eids = [ep["id"] for ep in batch]
        if any(eid in seen or eid not in episodes for eid in eids) or len(set(eids)) != len(eids):
            raise EpisodeFenceError("Episode is outside the assignment or is assigned twice")
        seen.update(eids)
        _check_scope({"topic": topic, "episode_ids": eids}, space, domains, episodes)
        for ep in batch:
            if ep["drafts"] != episodes[ep["id"]]["drafts"] or episodes[ep["id"]]["topic_id"]:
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
                            "domain": topic["domain"],
                            "create_time": min(starts),
                            "update_time": max(ends),
                        }
                    ),
                )
            )
        else:
            ids[topic["id"]] = topic["id"]

    fresh = _snapshots(cur, space, list(ids))
    for assignment in plan["assignments"]:
        basis = assignment["topic"]
        if basis["id"] in ids:
            current = fresh.get(basis["id"])
            if current is None or current["domain_id"] != domains[basis["domain"]]:
                raise VersionConflictError("Attachment target no longer in scope")
            if _entry_version(current) != _entry_version(basis):
                raise VersionConflictError("Topic changed before Stage 3 attachment")
    if creates:
        change = TopicChangeSet(
            space_id=space,
            accept_time=min(ep["accept_time"] for ep in episodes.values()),
            creates=[value for _, value in creates],
        )
        results = write_change_set(cur, change, schema=current_schema(cur))
        ids.update({key: row.topic_id for (key, _), row in zip(creates, results, strict=True)})
    return ids, [ids[key] for key, _ in creates]


def _entry_version(topic: dict) -> int:
    return topic["version"] - ((topic.get("extra") or {}).get("metadata_writes") or 0)


def _bind(cur: Any, plan: dict, ids: dict, created: list[str]) -> None:
    space = plan["space_id"]
    fresh = _snapshots(cur, space, list(ids.values()))
    for assignment in plan["assignments"]:
        basis = assignment["topic"]
        tid = ids[basis["id"]]
        topic = fresh[tid]
        eids = [ep["id"] for ep in assignment["episodes"]]
        extra = topic["extra"] or {}
        marks = {"metadata_generation": (extra.get("metadata_generation") or 0) + 1}
        for field in ("metadata_pending", "metadata_context"):
            marks[field] = list(dict.fromkeys([*(extra.get(field) or []), *eids]))
        if tid in created:
            marks.update(created_by_episode_id=eids[0], deliverable=basis.get("deliverable"))
        mark_topics(cur, [tid], marks)
        cur.execute("UPDATE episodes SET topic_id = %s WHERE id = ANY(%s)", (tid, eids))
    snapshots = _snapshots(cur, space, list(ids.values()))
    for assignment in plan["assignments"]:
        assignment["topic"] = snapshots[ids[assignment["topic"]["id"]]]
    for update in plan["staged_updates"]:
        if update.get("topic_id"):
            update["topic_id"] = ids[update["topic_id"]]


def attach_plan(
    store: PostgresAddStore,
    plan: dict,
    *,
    carrier_id: str | None = None,
    attempt: int | None = None,
    work_token: str | None = None,
) -> dict:
    """Persist Episode ownership, metadata work, and the replayable Entry plan atomically."""
    if not plan["assignments"]:
        return plan
    if plan["episode_id"] != carrier_id:
        raise EpisodeFenceError("Attachment carrier differs from the organizing Episode")
    out = deepcopy(plan)
    space = plan["space_id"]
    formation = plan["formation"]
    owner = carrier_id or plan["assignments"][0]["episodes"][0]["id"]
    with store.transaction() as cur:
        scope = read_space(cur, space, lock=True)
        current = load_episode(cur, owner, lock=True)
        if current is None or current["space_id"] != space:
            raise EpisodeFenceError("Attachment owner no longer exists in the Space")
        _fence(scope, current["accept_time"])
        now = scope["commit_clock"]
        if carrier_id:
            work = current["organize_result"].get("work") or {}
            if (
                current["stage"] != "organizing"
                or current["outcome"] != "pending"
                or current["attempt"] != attempt
                or work_token != work.get("token")
                or (work.get("until") and time_key(work["until"]) <= time_key(now))
            ):
                raise VersionConflictError("Attachment worker no longer owns its processing lease")
            if existing := current["attached_plan"]:
                return existing
            key = f"episode:{owner}"
        else:
            key = f"formation:{space}:{formation['version']}"
            existing = current["organize_result"].get("formation_plan")
            if existing and existing["attachment"]["key"] == key:
                return existing
        if formation and scope["formation_version"] != formation["version"]:
            raise VersionConflictError("Default Topic Formation changed before assignment")
        episodes = _staged_episodes(cur, out, current if carrier_id else None)
        for ep in episodes.values():
            _fence(scope, ep["accept_time"])
            _assert_witnesses(cur, ep)
        ids, created = _attach_topics(cur, out, episodes)
        _bind(cur, out, ids, created)
        out["attachment"] = {"key": key, "owner": owner, "created_topic_ids": created}
        if formation:
            _write_staged_updates(
                cur, out, episodes, {v: v for v in ids.values()}, now, skip=carrier_id
            )
            _advance_formation(cur, space, now)
        field = "attached_plan" if carrier_id else "formation_plan"
        cur.execute(
            """UPDATE add_jobs SET organize_result = organize_result || %s::jsonb
               WHERE episode_id = %s""",
            (json_value({field: out}), owner),
        )
        if created and store.retrieval_index:
            sync_space(cur, scope["project_id"], space)
            publish_topics(cur, scope["project_id"], space, created, now)
    return out
