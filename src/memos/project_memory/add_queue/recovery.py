"""Operator diagnostics and explicit replay of a single failed Add stage."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_memory.add_store import read_space, record_event, stage_name
from memos.project_memory.entry_checkpoint import digest


if TYPE_CHECKING:
    from memos.project_memory.add_store import PostgresAddStore


logger = get_logger(__name__)
_RETRYABLE = {
    "MODEL_CALL_FAILED",
    "STORE_UNAVAILABLE",
    "VERSION_CONFLICT",
    "LEASE_EXPIRED",
    "ModelError",
    "TimeoutError",
    "ConnectionError",
    "OperationalError",
    "InterfaceError",
    "ProjectDBError",
    "VersionConflictError",
}


def _version(cur: Any, job: dict) -> str | None:
    """Bind one operator decision to the failed run, its inputs and any partial writes."""
    if job["reason"] not in _RETRYABLE or job["failed_stage"] not in (1, 2, 3, 4):
        return None
    cur.execute(sql.load_episode(False), (job["episode_id"],))
    ep = cur.fetchone()
    if not ep or ep["stage"] != 6 or ep["update_time"] != job["update_time"]:
        return None
    data = ep["organize_result"] or {}
    if (
        job["lease_until"] is not None
        or ep["receipt_topic_ids"]
        or "receipt" in data
        or "lanes" in data
        or any(d.get("committed") for d in ep["drafts"])
        or (ep["cleared_at"] and ep["cleared_at"] >= ep["accept_time"])
    ):
        return None
    cur.execute(
        sql.EPISODE_MESSAGES,
        (ep["project_id"], ep["conversation_key"], ep["message_seq_start"], ep["message_seq_end"]),
    )
    rows = cur.fetchall()
    return digest([job["failed_stage"], ep, rows]) if rows else None


def _inspect(cur: Any, space_id: str, episode_id: str) -> dict | None:
    cur.execute(sql.ADD_JOB_DIAGNOSIS, (space_id, episode_id))
    job = cur.fetchone()
    if not job:
        return None
    error = job.pop("error") or {}
    job["reason"] = error.get("reason") or error.get("type")
    job["version"] = _version(cur, job) if job["state"] == "failed" else None
    if job["state"] == "waiting":
        cur.execute(sql.ADD_BLOCKERS)
        for block in cur.fetchall():
            if episode_id in block["waiting_ids"]:
                job.update(
                    state="blocked",
                    blocker_id=block["blocker_id"],
                    blocked_since=block["blocked_since"],
                    failed_stage=block["failed_stage"],
                    reason=block["reason"],
                    affected_tasks=block["affected_tasks"],
                )
                break
    return dict(job)


class AddRecovery:
    """Internal operations only. Never release a successor by skipping its predecessor."""

    def __init__(self, store: PostgresAddStore) -> None:
        self.store = store

    def blocked(self) -> list[dict]:
        with self.store.transaction(readonly=True) as cur:
            cur.execute(sql.ADD_BLOCKERS)
            return [dict(row) for row in cur.fetchall()]

    def warn_if_blocked(self) -> None:
        blocked = self.blocked()
        if blocked:
            first = blocked[0]
            logger.warning(
                "Project Add blocked conversations=%d oldest_seconds=%s episode=%s "
                "failed_stage=%s affected_tasks=%s reason=%s",
                len({(b["space_id"], b["conversation_key"]) for b in blocked}),
                first["wait_seconds"],
                first["blocker_id"],
                first["failed_stage"],
                first["affected_tasks"],
                first["reason"],
            )

    def inspect(self, space_id: str, episode_id: str) -> dict | None:
        with self.store.transaction(readonly=True) as cur:
            cur.execute(sql.REPEATABLE_READ)
            return _inspect(cur, space_id, episode_id)

    def replay(self, space_id: str, episode_id: str, version: str) -> bool:
        """After resolving the reported fault, requeue exactly the inspected failure once."""
        if not version:
            return False
        with self.store.transaction() as cur:
            if not read_space(cur, space_id, lock=True):
                return False
            cur.execute(sql.lock_add_job(), (episode_id,))
            job = _inspect(cur, space_id, episode_id)
            if not job or job["version"] != version:
                return False
            cur.execute(sql.REPLAY_ADD_JOB, (space_id, episode_id))
            if not cur.rowcount:
                return False
            record_event(
                cur,
                None,
                episode_id,
                "replayed",
                stage=stage_name(job["failed_stage"]),
                attempt=job["attempt"],
                detail={"reason": job["reason"], "version": version},
            )
            return True
