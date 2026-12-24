"""Operator diagnostics and explicit replay of a single failed Add stage."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_memory.add_index import summary_key, summary_vector
from memos.project_memory.add_store import json_value, read_space, record_event, stage_name
from memos.project_memory.entry_checkpoint import digest
from memos.project_memory.judge import ModelError


if TYPE_CHECKING:
    from collections.abc import Callable

    from memos.project_memory.add_store import PostgresAddStore


logger = get_logger(__name__)
_RETRYABLE = {
    "ADD_STAGE_TIMEOUT",
    "MODEL_CALL_FAILED",
    "STORE_UNAVAILABLE",
    "VERSION_CONFLICT",
    "VERSION_CONFLICT_RETRY_EXHAUSTED",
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
        # Legacy accept_time may be ahead of PostgreSQL. The failed transition
        # stamps update_time in the database, an upper bound on actual acceptance.
        or (ep["cleared_at"] and ep["cleared_at"] >= min(ep["accept_time"], ep["update_time"]))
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

    def __init__(
        self,
        store: PostgresAddStore,
        *,
        embedder: Callable[[list[str]], list[list[float]]] | None = None,
        model_id: str | None = None,
    ) -> None:
        self.store = store
        self.embedder = embedder
        self.model_id = model_id

    def backfill_summary(self, space_id: str, episode_id: str) -> bool:
        """Repair a completed Episode without replaying extraction, assignment or entries."""
        if self.embedder is None:
            return False
        with self.store.transaction(readonly=True) as cur:
            cur.execute(sql.MISSING_SUMMARY_VECTOR, (space_id, episode_id))
            row = cur.fetchone()
        if not row:
            return False
        summary = row["episode_summary"]
        key = summary_key(summary, self.model_id, self.store.dim)
        if row["key"] and row["key"] != key:
            return False
        try:
            vector = summary_vector(self.embedder, summary, self.store.dim)
        except ModelError:
            return False
        if not vector:
            return False
        with self.store.transaction() as cur:
            if not read_space(cur, space_id, lock=True):
                return False
            cur.execute(sql.LOCK_MISSING_SUMMARY_VECTOR, (space_id, episode_id))
            if cur.fetchone() != row:
                return False
            cur.execute(
                sql.RESTORE_SUMMARY_VECTOR,
                (
                    vector,
                    episode_id,
                    space_id,
                    summary,
                    json_value({"status": "ready", "key": key}),
                ),
            )
            return cur.rowcount == 1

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
