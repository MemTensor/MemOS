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


def acquire(store: Any, space: str, owner: str, token: str, keys: list[str]) -> bool:
    if not keys:
        return True
    with store.transaction() as cur:
        scope = read_space(cur, space, lock=True)
        if not scope:
            raise LeaseLostError("Missing coordination Space")
        now = scope["commit_clock"].timestamp()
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
        allowed = True
        for row in waiters:
            if row["episode_id"] == owner:
                before = False
                continue
            other = row["hot"]
            if other.get("until", now + 1) <= now or set(keys).isdisjoint(other.get("keys", ())):
                continue
            if before or (row["token"] and other.get("holder") == row["token"]):
                allowed = False
                break
        hot.update(holder=token if allowed else None, keys=sorted(keys))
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
    return result
