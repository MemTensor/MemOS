"""Only groups that actually contended enter a short-lived per-target queue."""

from __future__ import annotations

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_merge import VersionConflictError
from .add_store import json_value, read_space
from .entry_budget import MAX_SECONDS


def targets(failures: list[dict]) -> list[str]:
    return sorted(
        {
            f"{f.get('entry_type', 'entry')}:{key}"
            for f in failures
            for key in f.get("roots", f.get("entry_ids", []))
            if f.get("reason") in {"version_conflict", "entry_not_in_topic"}
        }
    )


def registration(changes: dict, failures: list[dict], until: float) -> dict:
    groups = []
    for failure in failures:
        if not targets([failure]):
            continue
        ids = set(failure["entry_ids"])
        drafts = {
            did: {
                "kind": item["kind"],
                "episode_id": item.get("episode_id"),
                "entries": sorted(ids.intersection(item["entries"])),
                "unresolved": True,
            }
            for did, item in changes["draft_entries"].items()
            if ids.intersection(item["entries"])
        }
        groups.append({"failure": failure, "drafts": drafts})
    return {"keys": targets(failures), "groups": groups, "until": until}


def defer_groups(plan: dict, hot: dict, blocked: set[str]) -> list[dict]:
    """Only mute drafts in the in-memory work copy. Disk still has the open operations."""
    groups = hot.get("groups", [])
    waiting = set()
    while True:
        pending = [
            g
            for g in groups
            if not blocked.isdisjoint(targets([g["failure"]]))
            or not waiting.isdisjoint(g["drafts"])
        ]
        linked = {did for g in pending for did in g["drafts"]}
        if linked == waiting:
            break
        waiting = linked
    if not waiting:
        return []
    episodes = (
        [plan["staging_episode"]]
        if plan.get("staging_episode")
        else [ep for a in plan["assignments"] for ep in a["episodes"]]
    )
    drafts = [d for ep in episodes for d in ep["drafts"] if not d.get("committed")]
    if not any(d["draft_id"] not in waiting for d in drafts):
        return []
    for draft in drafts:
        if draft["draft_id"] in waiting:
            draft["committed"] = True
    return pending


def carry_deferred(changes: dict, groups: list[dict]) -> None:
    for group in groups:
        for did, item in group["drafts"].items():
            dest = changes["draft_entries"].setdefault(did, item.copy())
            dest["entries"] = sorted(set(dest["entries"]) | set(item["entries"]))
        changes.setdefault("deferred_failures", []).append({**group["failure"], "deferred": True})


def acquire(
    store: Any,
    space: str,
    owner: str,
    token: str,
    keys: list[str],
    *,
    plan: dict | None = None,
    deferred: list | None = None,
) -> bool:
    if not keys:
        return True
    with store.transaction() as cur:
        scope = read_space(cur, space, lock=True)
        if not scope:
            raise LeaseLostError("Missing coordination Space")
        now = scope["commit_clock"].timestamp()
        cur.execute(sql.lock_add_job(), (owner,))
        cur.execute(sql.HOT_WAITERS, (space,))
        waiters = cur.fetchall()
        ours = next((r for r in waiters if r["episode_id"] == owner), None)
        if not ours or ours["token"] != token:
            raise LeaseLostError("Lost entry ownership")
        hot = ours["hot"]
        until = hot.setdefault("until", now + MAX_SECONDS)
        if until <= now:
            raise VersionConflictError("Entry coordination timed out")
        before = True
        blocked = set()
        for row in waiters:
            if row["episode_id"] == owner:
                before = False
                continue
            other = row["hot"]
            if other.get("until", now + 1) <= now or set(keys).isdisjoint(other.get("keys", ())):
                continue
            if before:
                blocked.update(other["keys"])
            elif row["token"] and other.get("holder") == row["token"]:
                blocked.update(other.get("held", other["keys"]))
        blocked.intersection_update(keys)
        if blocked and plan is not None and deferred is not None:
            deferred.extend(defer_groups(plan, hot, blocked))
            for group in deferred:
                blocked.update(targets([group["failure"]]))
        allowed = not blocked or bool(deferred)
        hot.update(
            holder=token if allowed else None, held=sorted(set(keys) - blocked), keys=sorted(keys)
        )
        cur.execute(sql.HOT_HOLD, (json_value({"s4_hot": hot}), owner, token, token))
        if not cur.rowcount:
            raise LeaseLostError("Lost coordinator claim")
        return allowed


def counts(retry: dict, failures: list[dict], pending: list[str], prior: int) -> dict:
    """A group inherits its most-used member budget if a new link joins groups."""
    previous = retry.get("counts", {})
    fallback = 0 if previous else int(retry.get("round", 0))
    result = {}
    for group in [*[f["entry_ids"] for f in failures], *[[f"topic:{k}"] for k in pending]]:
        count = max((previous.get(k, fallback) for k in group), default=0) + prior + 1
        result.update(dict.fromkeys(group, count))
    for failure in failures:
        if failure.get("deferred"):
            for key in failure["entry_ids"]:
                result[key] = previous.get(key, fallback)
    return result
