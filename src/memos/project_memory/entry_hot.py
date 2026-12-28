"""Only groups that actually contended enter a short-lived per-target queue."""

from __future__ import annotations

from collections import deque
from threading import Lock
from time import time
from typing import Any

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_store import json_value, read_space
from .config import s4_settings
from .decision_targets import follow_target, lineage
from .entry_groups import components
from .entry_progress import applies_to
from .types import time_key


logger = get_logger(__name__)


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
            for key in keys:
                live = {claim for _, claim, roots in order if claim and key in roots}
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


def _queued(failure: dict) -> bool:
    if failure.get("reason") != "version_conflict" or failure.get("overwrite"):
        return False
    kind = failure.get("entry_type")
    action = failure.get("write_type") or "modify"
    return (kind == "decision" and action == "modify") or (
        kind == "experience" and action in {"modify", "update", "refute"}
    )


def targets(failures: list[dict]) -> list[str]:
    return sorted(
        {
            f"{f['entry_type']}:{key}"
            for f in failures
            if _queued(f)
            for key in f.get("roots", f.get("entry_ids", ()))
        }
    )


def routes(groups: list[dict]) -> dict:
    """Compact inputs to the SQL equivalent of follow_target, keyed by current queue."""
    routes = {}
    for group in groups:
        f = group["failure"]
        for key in targets([f]):
            if f["entry_type"] == "decision":
                epoch = time_key(f.get("chat_time"))
                opts = {
                    "mode": f.get("target_mode", "latest"),
                    "historical": bool(f.get("historical_ref")),
                    "topics": f.get("topic_ids") or [],
                }
                if epoch != float("-inf"):
                    opts["epoch"] = epoch
                if f.get("conversation_id") and type(f.get("message_seq")) is int:
                    opts.update(conversation=f["conversation_id"], seq=f["message_seq"])
            else:
                edit = f.get("experience_actions", {}).get(key.removeprefix("experience:"), {})
                if not edit.get("destination_id") or not edit.get("split_topics"):
                    continue
                opts = {"destination": edit["destination_id"], "topics": edit["split_topics"]}
            routes.setdefault(key, []).append(opts)
    return routes


def _experience_branches(cur: Any, space: str, rows: list[dict]) -> dict:
    ids = {
        edit["destination_id"]
        for row in rows
        for group in row["hot"].get("groups", ())
        for edit in group["failure"].get("experience_actions", {}).values()
        if edit.get("destination_id") and edit.get("split_topics")
    }
    if not ids:
        return {}
    cur.execute(sql.HOT_EXPERIENCE_BRANCHES, (space, sorted(ids)))
    return {r["id"]: r for r in cur.fetchall()}


def _live_waiters(cur: Any, space: str) -> list[dict]:
    """Resolve each edit separately. Fixed and moving waiters can share a predecessor."""
    cur.execute(sql.HOT_WAITERS, (space,))
    rows = cur.fetchall()
    _resolve_waiters(cur, space, rows)
    return rows


def _resolve_waiters(cur: Any, space: str, rows: list[dict]) -> None:
    branches = _experience_branches(cur, space, rows)
    roots = {
        root
        for row in rows
        for group in row["hot"].get("groups", ())
        if (f := group["failure"]).get("entry_type") == "decision" and _queued(f)
        for root in f.get("roots", ())
    }
    chain = lineage(cur, space, sorted(roots)) if roots else {}
    for row in rows:
        state = row["hot"]
        if not state.get("groups"):
            continue  # legacy key-only lease
        held = set(state.get("held", ()))
        resolved = set()
        for group in state["groups"]:
            failure = group["failure"]
            if not _queued(failure):
                continue
            previous = targets([failure])
            if failure["entry_type"] == "decision" and failure.get("roots"):
                failure["roots"] = [
                    follow_target(chain, source, failure) for source in failure["roots"]
                ]
            else:
                for i, key in enumerate(failure.get("roots", ())):
                    edit = failure.get("experience_actions", {}).get(key, {})
                    branch = branches.get(edit.get("destination_id"))
                    scope = edit.get("split_topics")
                    if (
                        branch
                        and branch["source"] == key
                        and scope
                        and set(scope).issubset(branch["topic_ids"])
                    ):
                        failure["roots"][i] = branch["id"]
            if not held.isdisjoint(previous):
                resolved.update(targets([failure]))
        state["keys"] = targets([g["failure"] for g in state["groups"]])
        state["held"] = sorted(resolved)
        state["routes"] = routes(state["groups"])


def lock_targets(cur: Any, space: str, keys: list[str]) -> None:
    """Hold the transaction keys of all contested logical entries in a single pass."""
    if keys:
        cur.execute(sql.LOCK_HOT_TARGETS, (space, keys))


def reserved(cur: Any, space: str, owner: str | None, acquired: list[str]) -> set[str]:
    """Fence edits discovered during preparation without reserving their aliases."""
    busy = set()
    held = set(acquired)
    for row in _live_waiters(cur, space):
        state = row["hot"]
        if row["episode_id"] == owner:
            held.update(state.get("held", ()))
        else:
            busy.update(state.get("keys", ()))
    return busy - held


def _part(item: dict, ids: set[str]) -> dict:
    part = {"kind": item["kind"], "episode_id": item.get("episode_id"), "entries": sorted(ids)}
    for key in ("modifications", "experience_actions"):
        if key in item:
            part[key] = {k: v for k, v in item[key].items() if k in ids}
    if "owners" in item:
        part["owners"] = {k: sorted(ids.intersection(v)) for k, v in item["owners"].items()}
    return part


def _positions(group: dict):
    """A retry owns its arrival only while it still needs the same set of locks."""
    roots = tuple(targets([group["failure"]]))
    for did, item in group["drafts"].items():
        for entry in item["entries"]:
            yield roots, did, item.get("modifications", {}).get(entry, entry)


def registration(
    changes: dict,
    failures: list[dict],
    until: float,
    *,
    previous: dict | None = None,
    now: float | None = None,
) -> dict:
    previous = previous or {}
    now = time() if now is None else now
    arrivals = {
        position: group["failure"].get("queued_at", previous.get("entered", now))
        for group in previous.get("groups", ())
        for position in _positions(group)
    }
    groups = []
    for failure in failures:
        if not targets([failure]):
            continue
        ids = set(failure["entry_ids"])
        drafts = {
            did: _part(item, entries)
            for did, item in changes["draft_entries"].items()
            if applies_to(failure, did) and (entries := ids.intersection(item["entries"]))
        }
        if drafts:
            group = {"failure": failure, "drafts": drafts}
            # Repeated conflicts produce fresh failure objects, unlike deferred
            # operations which already carry their original arrival.
            arrival = min(
                (arrivals[pos] for pos in _positions(group) if pos in arrivals), default=now
            )
            failure.setdefault("queued_at", arrival)
            groups.append(group)
    keys = targets([g["failure"] for g in groups])
    state = {"keys": keys, "groups": groups, "until": until}
    if keys:
        state["routes"] = routes(groups)
        state["entered"] = min(g["failure"]["queued_at"] for g in groups)
        state["queue_only"] = len(groups) == len(failures) and not changes.get("pending_overviews")
    return state


def _open_drafts(plan: dict):
    episodes = (
        [plan["staging_episode"]]
        if plan.get("staging_episode")
        else [ep for a in plan["assignments"] for ep in a["episodes"]]
    )
    return [draft for ep in episodes for draft in ep["drafts"] if not draft.get("committed")]


def mute_deferred(plan: dict, groups: list[dict]) -> None:
    """Limit the work copy to the unblocked targets of each draft."""
    waiting = {}
    for group in groups:
        for did, item in group["drafts"].items():
            waiting.setdefault(did, set()).update(item["entries"])
    for draft in _open_drafts(plan):
        blocked = waiting.get(draft["draft_id"])
        if not blocked:
            continue
        available = set(draft.get("retry_entry_ids", ())) - blocked
        if not available:
            draft["committed"] = True
            continue
        draft["retry_entry_ids"] = sorted(available)
        draft["required_entry_ids"] = sorted(
            available.intersection(draft.get("required_entry_ids", ()))
        )
        if "experience_actions" in draft:
            draft["experience_actions"] = {
                k: v for k, v in draft["experience_actions"].items() if k in available
            }


def defer_groups(plan: dict, hot: dict, blocked: set[str]) -> list[dict]:
    # _live_waiters has already resolved each operation's destination. A multi-root
    # edit must hold all its roots or none. Sharing a draft alone creates no dependency.
    groups = hot.get("groups", ())
    links = [targets([g["failure"]]) for g in groups]
    busy = set(blocked)
    for related in components(links):
        if not busy.isdisjoint(related):
            busy.update(related)
    pending = [g for g, keys in zip(groups, links, strict=True) if not busy.isdisjoint(keys)]
    if not pending:
        return []
    mute_deferred(plan, pending)
    for group in pending:
        group["failure"].setdefault("queued_at", hot.get("entered", time()))
    return (
        pending
        if _open_drafts(plan)
        or any(
            not a.get("overview_done")
            for a in plan.get("assignments", ())
            if plan.get("attachment")
        )
        else []
    )


def carry_deferred(changes: dict, groups: list[dict]) -> None:
    for group in groups:
        for did, item in group["drafts"].items():
            dest = changes["draft_entries"].setdefault(did, item.copy())
            dest["entries"] = sorted(set(dest["entries"]) | set(item["entries"]))
            for key in ("modifications", "experience_actions"):
                if key in item:
                    dest.setdefault(key, {}).update(item[key])
            for tid, ids in item.get("owners", {}).items():
                owners = dest.setdefault("owners", {})
                owners[tid] = sorted(set(owners.get(tid, ())) | set(ids))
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
        if not read_space(cur, space, lock=True, shared=True):
            raise LeaseLostError("Missing coordination Space")
        cur.execute(sql.HOT_OWNER, (owner, space))
        candidate = cur.fetchone()
        if not candidate:
            raise LeaseLostError("Lost entry ownership")
        _resolve_waiters(cur, space, [candidate])
        locked = candidate["hot"]["keys"]
        lock_targets(cur, space, locked)
        # A predecessor may have committed a new holder while we waited. Read
        # the queue in a fresh statement, including the current lease token.
        waiters = _live_waiters(cur, space)
        ours = next((r for r in waiters if r["episode_id"] == owner), None)
        if not ours or ours["token"] != token:
            raise LeaseLostError("Lost entry ownership")
        hot = ours["hot"]
        keys = hot["keys"]
        if not set(keys).issubset(locked):
            # A Decision moved or an Experience split. Never extend the lock
            # set out of order. The next claim resolves the new destinations.
            return False
        cur.execute(sql.CURRENT_TIME)
        now = cur.fetchone()["current_time"].timestamp()
        # A queue deadline expiring is a chance to rebuild from current leases,
        # never a reason to consume a draft retry or evict a live holder.
        if hot.get("until", 0) <= now:
            hot["until"] = now + s4_settings().hot_seconds
        order = []
        blocked = set()
        predecessors = {}
        before = True
        for row in waiters:
            other = row["hot"]
            roots = other.get("keys", [])
            order.append((row["episode_id"], row["token"], roots))
            if row["episode_id"] == owner:
                before = False
                continue
            if not before:
                if not row["token"] or other.get("holder") != row["token"]:
                    continue
                roots = other.get("held", other["keys"])
            for root in roots:
                blocked.add(root)
                predecessors.setdefault(root, row["episode_id"])
        blocked.intersection_update(keys)
        if blocked and plan is not None and deferred is not None:
            deferred.extend(defer_groups(plan, hot, blocked))
            for group in deferred:
                blocked.update(targets([group["failure"]]))
        allowed = not blocked or bool(deferred)
        if allowed and plan is not None:
            allowed = queues.enter(
                space, owner, token, [k for k in keys if k not in blocked], order
            )
        hot.update(
            holder=token if allowed else None, held=sorted(set(keys) - blocked), keys=sorted(keys)
        )
        cur.execute(sql.HOT_HOLD, (json_value({"s4_hot": hot}), owner, token, token))
        if not cur.rowcount:
            raise LeaseLostError("Lost coordinator claim")
        logger.info(
            "s4_hot space=%s episode=%s held=%s blocked=%s predecessors=%s queue_ms=%s",
            space,
            owner,
            hot["held"] if allowed else [],
            sorted(blocked),
            {k: predecessors[k] for k in sorted(blocked) if k in predecessors},
            max(0, round((now - hot.get("entered", now)) * 1000)),
        )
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
