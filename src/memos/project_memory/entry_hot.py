"""Only groups that actually contended enter a short-lived per-target queue."""

from __future__ import annotations

from collections import deque
from threading import Lock
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_store import json_value, read_space
from .config import s4_settings
from .entry_groups import components


class HotQueues:
    """A bounded FIFO per logical entry, reconstructed from the live lease order.

    Never sleep on an S4 thread. The durable jobs beyond the in-memory prefix
    stay eligible on a future claim. A stale token cannot release its successor.
    """

    def __init__(self, size: int) -> None:
        self.size = size
        self.lock = Lock()
        self.queues: dict[tuple[str, str], deque[str]] = {}
        self.holders: dict[tuple[str, str], str] = {}

    def enter(
        self,
        space: str,
        owner: str,
        token: str,
        keys: list[str],
        order: list[tuple[str, str | None, list[str]]],
    ) -> bool:
        with self.lock:
            ready = {}
            live = {claim for _, claim, _ in order if claim}
            for key in keys:
                slot = (space, key)
                holder = self.holders.get(slot)
                if holder and holder != token and holder in live:
                    return False
                queue = deque()
                for eid, _, roots in order:
                    if key in roots:
                        queue.append(eid)
                        if len(queue) == self.size:
                            break
                if not queue or queue[0] != owner:
                    return False
                ready[slot] = queue
            for slot, queue in ready.items():
                self.queues[slot] = queue
                self.holders[slot] = token
            return True

    def held(self, space: str, token: str) -> list[str]:
        with self.lock:
            return [
                key
                for (scope, key), holder in self.holders.items()
                if scope == space and holder == token
            ]

    def release(self, space: str, token: str) -> None:
        with self.lock:
            for slot in [k for k, t in self.holders.items() if k[0] == space and t == token]:
                del self.holders[slot]
                del self.queues[slot]


queues = HotQueues(s4_settings().queue_size)


def _aliases(cur: Any, space: str, waiters: list[dict]) -> dict[str, str]:
    """A new active Decision gets a different ID. Old waiters still name its predecessor."""
    decision_ids = {
        k.split(":", 1)[1]
        for r in waiters
        for k in r["hot"].get("keys", [])
        if k.startswith("decision:")
    }
    if not decision_ids:
        return {}
    cur.execute(sql.HOT_DECISION_PARENTS, (space, sorted(decision_ids)))
    return {"decision:" + r["id"]: "decision:" + r["parent_decision_id"] for r in cur.fetchall()}


def reserved(cur: Any, space: str, owner: str | None, acquired: list[str]) -> set[str]:
    """Fence new writers whose target only became known during the model call."""
    cur.execute(sql.HOT_WAITERS, (space,))
    waiters = cur.fetchall()
    aliases = _aliases(cur, space, waiters)
    busy = set()
    held = set(acquired)
    for row in waiters:
        hot = row["hot"]
        if row["episode_id"] == owner:
            held.update(aliases.get(k, k) for k in hot.get("held", ()))
        else:
            busy.update(aliases.get(k, k) for k in hot.get("keys", ()))
    # advance_job has already consumed the holder's lease at the final commit.
    result = busy - held
    result.update(k for k, v in aliases.items() if v in result)
    return result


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


def defer_groups(
    plan: dict, hot: dict, blocked: set[str], aliases: dict[str, str] | None = None
) -> list[dict]:
    """Defer a connected group together. Only mute drafts in the in-memory work copy."""
    groups = hot.get("groups", [])
    aliases = aliases or {}
    # Two separate failures may now refer to the same root after another replacement.
    # An operation linked to a deferred root must not run without acquiring that root.
    links = [
        [
            *(aliases.get(key, key) for key in targets([group["failure"]])),
            *(f"draft:{did}" for did in group["drafts"]),
        ]
        for group in groups
    ]
    busy = {aliases.get(key, key) for key in blocked}
    for related in components(links):
        if not busy.isdisjoint(related):
            busy.update(related)
    pending = [
        group for group, keys in zip(groups, links, strict=True) if not busy.isdisjoint(keys)
    ]
    waiting = {did for group in pending for did in group["drafts"]}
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
        changes.setdefault("deferred_failures", []).append(
            {**group["failure"], "deferred": True, "deferred_drafts": sorted(group["drafts"])}
        )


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
        aliases = _aliases(cur, space, waiters)
        hot = ours["hot"]
        # A queue deadline expiring is a chance to rebuild from current leases,
        # never a reason to consume a draft retry or evict a live holder.
        if hot.get("until", 0) <= now:
            hot["until"] = now + s4_settings().hot_seconds
        order = []
        blocked = set()
        before = True
        for row in waiters:
            other = row["hot"]
            roots = [aliases.get(k, k) for k in other.get("keys", ())]
            order.append((row["episode_id"], row["token"], roots))
            if row["episode_id"] == owner:
                before = False
                continue
            if before:
                blocked.update(roots)
            elif row["token"] and other.get("holder") == row["token"]:
                blocked.update(aliases.get(k, k) for k in other.get("held", other["keys"]))
        blocked = {k for k in keys if aliases.get(k, k) in blocked}
        if blocked and plan is not None and deferred is not None:
            deferred.extend(defer_groups(plan, hot, blocked, aliases))
            for group in deferred:
                blocked.update(targets([group["failure"]]))
        allowed = not blocked or bool(deferred)
        if allowed and plan is not None:
            allowed = queues.enter(
                space, owner, token, [aliases.get(k, k) for k in keys if k not in blocked], order
            )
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
