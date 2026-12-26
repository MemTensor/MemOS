"""Detached S4 ownership. Never change the completed Episode stage, error or lease."""

from __future__ import annotations

from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from hashlib import blake2b
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_merge import StaleSnapshot
from .add_store import json_value, load_episode, read_space
from .config import s4_settings
from .entry_budget import MAX_SECONDS
from .entry_conflicts import lock_space
from .entry_routing import retain_pending_routes


if TYPE_CHECKING:
    from collections.abc import Iterator

    from memos.configs.project_db import PostgresProjectDBConfig


_session: ContextVar[tuple[str, Any, int, int] | None] = ContextVar(
    "formation_session", default=None
)


def check_formation_session(space: str, *, cur: Any | None = None) -> None:
    """Fence pooled writes to the original backend, even if another worker now owns the key."""
    active = _session.get()
    if active is None:
        # Detached work invoked directly without a scan has only its own durable lease.
        return
    expected, conn, pid, key = active
    if expected != space:
        raise StaleSnapshot("Formation session belongs to another Space")
    if cur is None:
        try:
            with conn.cursor() as cursor:
                check_formation_session(space, cur=cursor)
        except conn.Error as exc:
            raise StaleSnapshot("Formation session disconnected") from exc
        return
    # A single bigint advisory key occupies the high/low OIDs, with objsubid=1.
    cur.execute(
        """SELECT 1 FROM pg_catalog.pg_locks WHERE locktype='advisory' AND granted
           AND mode='ExclusiveLock' AND pid=%s AND classid=%s AND objid=%s AND objsubid=1""",
        (pid, (key >> 32) & 0xFFFFFFFF, key & 0xFFFFFFFF),
    )
    if not cur.fetchone():
        raise StaleSnapshot("Formation session lost its Space lock")


@contextmanager
def formation_session(config: PostgresProjectDBConfig, space_id: str) -> Iterator[bool]:
    """Serialize scan and flush across processes without holding a transaction or a pool slot.

    Session locks survive commits. Use a dedicated connection so a pooled caller cannot
    inherit the lock, and a crash or an exception releases it on disconnect.
    """
    try:
        import psycopg2
    except ImportError as exc:
        raise ImportError("Project memory Add requires the psycopg2 PostgreSQL driver") from exc

    scope = f"formation:{config.schema_name}:{space_id}".encode()
    key = int.from_bytes(blake2b(scope, digest_size=8).digest(), "big", signed=True)
    with closing(
        psycopg2.connect(
            host=config.host,
            port=config.port,
            dbname=config.db_name,
            user=config.user,
            password=config.password,
            connect_timeout=10,
            keepalives_idle=30,
            keepalives_interval=10,
            keepalives_count=5,
        )
    ) as conn:
        conn.autocommit = True
        with conn.cursor() as cur:
            if conn.server_version >= 140000:
                cur.execute("SET idle_session_timeout = 0")
            cur.execute("SELECT pg_backend_pid(), pg_try_advisory_lock(%s)", (key,))
            pid, acquired = cur.fetchone()
        token = _session.set((space_id, conn, pid, key))
        try:
            yield acquired
        finally:
            _session.reset(token)
            if acquired:
                # A disconnected backend already released the lock. Preserve the original error.
                with suppress(psycopg2.Error), conn.cursor() as cur:
                    cur.callproc("pg_advisory_unlock", (key,))


class FormationRun:
    def __init__(self, store: Any, plan: dict):
        self.store = store
        self.space = plan["space_id"]
        self.attachment = plan["attachment"]
        self.owner = self.attachment["owner"]
        self.token = str(uuid4())
        self.state: dict = {}
        self.split: list[dict] = []

    def _write(self, cur: Any) -> None:
        cur.execute(
            sql.MERGE_ORGANIZE_RESULT, (json_value({"formation_run": self.state}), self.owner)
        )

    def _isolate(self, cur: Any, plan: dict) -> list[dict]:
        """Give each assigned Episode its last attempt under its own durable claim.

        The original owner only carried the batch. It need not be the failing Episode.
        Keep the original assignments, progress and evidence, without repeating S3.
        """
        from .add_attachment import _plan_view

        members = {}
        for assignment in plan["assignments"]:
            for episode in assignment["episodes"]:
                members.setdefault(episode["id"], []).append({**assignment, "episodes": [episode]})
        if len(members) < 2:
            return []
        parts = []
        accepted = {}
        for eid in sorted(members):
            row = load_episode(cur, eid, lock=True)
            if not row or row["space_id"] != self.space:
                raise LeaseLostError("Formation member disappeared")
            if eid != self.owner and row["organize_result"].get("formation_plan"):
                raise LeaseLostError("Formation member already has a plan")
            if row["receipt_topic_ids"] and not row["organize_result"].get("formation_partial"):
                continue
            assignments = members[eid]
            targets = {a["topic"]["id"] for a in assignments}
            key = f"{self.attachment['key']}:{eid}"
            part = {
                **plan,
                "assignments": assignments,
                **{
                    field: {
                        did: draft
                        for did, draft in plan.get(field, {}).items()
                        if draft["episode_id"] == eid
                    }
                    for field in ("s4_conflicts", "s4_committed")
                },
                "staged_updates": [u for u in plan["staged_updates"] if u["episode_id"] == eid],
                "attachment": {
                    "owner": eid,
                    "key": key,
                    "created_topic_ids": [
                        tid for tid in self.attachment["created_topic_ids"] if tid in targets
                    ],
                },
            }
            retain_pending_routes(part)
            _plan_view(part)
            accepted[eid] = row["accept_time"]
            parts.append(part)
        if not parts:
            return []
        cur.execute(sql.FORMATION_RECEIPT, (json_value({}), self.owner))
        for part in parts:
            attachment = part["attachment"]
            state = {"key": attachment["key"], "failures": 2, "records": {}}
            cur.execute(
                sql.MERGE_ORGANIZE_RESULT,
                (json_value({"formation_plan": part, "formation_run": state}), attachment["owner"]),
            )
        # Split plans share one S4 handoff. Match the durable queue tie-break
        # so a follower cannot miss its one isolated attempt before its head runs.
        return sorted(
            parts, key=lambda p: (accepted[p["attachment"]["owner"]], p["attachment"]["owner"])
        )

    def claim(self, force: bool) -> tuple[dict | None, str | None]:
        with self.store.transaction() as cur:
            scope = lock_space(cur, self.space, self.owner, "formation_claim")
            check_formation_session(self.space, cur=cur)
            owner = load_episode(cur, self.owner, lock=True)
            if not scope or not owner or owner["space_id"] != self.space:
                return None, "FORMATION_REJECTED"
            data = owner["organize_result"]
            self.hot = (data.get("s4_hot") or {}).get("keys", [])
            self.hot_until = (data.get("s4_hot") or {}).get("until")
            plan = data.get("formation_plan")
            if not plan or plan["attachment"] != self.attachment:
                return None, "FORMATION_CONFLICT"
            now = scope["commit_clock"].timestamp()
            self.claimed_at = now
            state = data.get("formation_run") or {}
            if state.get("key") != self.attachment["key"]:
                state = {"key": self.attachment["key"], "records": {}, "failures": 0}
            # Legacy counters mixed version conflicts, claims and provider
            # errors. They are not evidence that an operation has timed out.
            if state.get("reason") == "VERSION_CONFLICT" and not state.get("operation_limits"):
                state["failures"] = 0
            state["operation_limits"] = True
            self.state = state
            expired = bool(state.get("token"))
            if expired:
                if state["until"] > now:
                    return None, "FORMATION_RUNNING"
                state.update(
                    failures=state["failures"] + 1,
                    reason="PREPARE_FAILED",
                    token=None,
                    expired=True,
                )
            # Lease expiry and storage outages say nothing about individual
            # inputs. Preserve their shared recovery checkpoint for manual retry.
            if (
                state["failures"] >= 2
                and not state.get("expired")
                and "provider_deadline" not in state
                and state.get("reason")
                in {
                    "PREPARE_FAILED",
                    "MODEL_CALL_FAILED",
                    "FORMATION_REJECTED",
                }
            ):
                self.split = self._isolate(cur, plan)
                if self.split:
                    return None, "FORMATION_SPLIT"
            if state["failures"] >= 3:
                if not force:
                    if expired:
                        self._write(cur)
                    return None, state["reason"]
                state.update(failures=2)
                state.pop("provider_deadline", None)
            if self.hot or any(not a.get("overview_done") for a in plan.get("assignments", [])):
                cur.execute(
                    sql.FORMATION_EDIT_READY,
                    (self.space, self.owner, self.owner),
                )
                if not cur.fetchone():
                    return None, "HOT_QUEUE_WAIT" if self.hot else "OVERVIEW_QUEUE_WAIT"
            state.pop("expired", None)
            state.update(token=self.token, until=now + MAX_SECONDS + 15)
            self._write(cur)
            return plan, None

    def _check(self, cur: Any) -> None:
        cur.execute(sql.lock_add_job(), (self.owner,))
        check_formation_session(self.space, cur=cur)
        cur.execute(
            sql.FORMATION_HELD, (self.owner, self.space, self.attachment["key"], self.token)
        )
        if not cur.fetchone():
            raise LeaseLostError("Formation lost ownership")

    def persist(self, delta: dict) -> None:
        with self.store.transaction() as cur:
            self._check(cur)
            self.state["records"].update(delta)
            self._write(cur)

    def release(
        self, reason: str, *, terminal: bool = False, deferred: bool = False, outage: bool = False
    ) -> None:
        with self.store.transaction() as cur:
            self._check(cur)
            deferred = deferred or reason in {"VERSION_CONFLICT", "HOT_QUEUE_WAIT"}
            # A provider outage says nothing about individual inputs. Preserve
            # the batch and its checkpoints instead of isolating its members.
            if outage:
                until = self.state.setdefault(
                    "provider_deadline", self.claimed_at + s4_settings().provider_timeout_seconds
                )
                terminal = self.claimed_at >= until
                deferred = not terminal
            elif reason != "POOL_BUSY":
                self.state.pop("provider_deadline", None)
            count = self.state["failures"] + int(not deferred)
            self.state.update(reason=reason, token=None, failures=3 if terminal else count)
            self._write(cur)


class FormationPlanning:
    """Coordinate the model call before a persisted assignment has an owner."""

    def __init__(self, store: Any, space: str, staged: list[dict]):
        from .entry_checkpoint import digest

        self.store = store
        self.space = space
        self.owner = staged[0]["id"]
        self.key = digest(sorted(ep["id"] for ep in staged))
        self.token = str(uuid4())

    def claim(self) -> str | None:
        with self.store.transaction() as cur:
            scope = read_space(cur, self.space, lock=True)
            check_formation_session(self.space, cur=cur)
            row = load_episode(cur, self.owner, lock=True)
            if not scope or not row or row["outcome"] != "staged":
                return "FORMATION_CONFLICT"
            progress = row["organize_result"].get("formation_planning") or {}
            now = scope["commit_clock"].timestamp()
            if progress.get("token") and progress["until"] > now:
                return "FORMATION_RUNNING"
            # Count abandoned calls only for this exact batch. Old singletons
            # and a new selection must not share their retry budget.
            self.failures = 0
            if progress.get("key") == self.key:
                self.failures = progress.get("failures", 0) + int(bool(progress.get("token")))
            cur.execute(
                sql.MERGE_ORGANIZE_RESULT,
                (
                    json_value(
                        {
                            "formation_planning": {
                                "key": self.key,
                                "token": self.token,
                                "until": now + MAX_SECONDS + 15,
                                "failures": self.failures,
                            }
                        }
                    ),
                    self.owner,
                ),
            )
        return None

    def attach(self, plan: dict) -> dict:
        """Fence the planning owner, which can differ from the first assigned Episode."""
        from .add_attachment import attach_plan

        with self.store.transaction() as cur:
            read_space(cur, self.space, lock=True)
            cur.execute(sql.lock_add_job(), (self.owner,))
            check_formation_session(self.space, cur=cur)
            cur.execute(sql.PLANNING_HELD, (self.owner, self.space, self.token))
            if not cur.fetchone():
                raise StaleSnapshot("Formation planning lost ownership")
            return attach_plan(cur, plan)

    def defer(self, staged: list[dict], reason: str) -> None:
        """Rotate the entire batch once, preserving the drafts even after repeated outages."""
        from .add_commit import _advance_formation, _fence, _staged_episodes, _write_staged_updates

        changes = {
            "space_id": self.space,
            "staged_updates": [
                {
                    "episode_id": ep["id"],
                    "expected_updated_at": ep["updated_at"],
                    "status": "active",
                    "attempts": ep["staged_attempts"] + 1,
                    "reason": reason,
                    "deferred": True,
                }
                for ep in staged
            ],
        }
        with self.store.transaction() as cur:
            scope = lock_space(cur, self.space, self.owner, "formation_defer")
            scoped = _staged_episodes(cur, changes)
            check_formation_session(self.space, cur=cur)
            cur.execute(sql.PLANNING_HELD, (self.owner, self.space, self.token))
            if not scope or not cur.fetchone():
                raise StaleSnapshot("Formation planning lost ownership")
            for row in scoped.values():
                _fence(scope, row["accept_time"])
            now = scope["commit_clock"]
            _write_staged_updates(cur, changes, scoped, {}, now)
            _advance_formation(cur, self.space, now)

    def finish(self, success: bool, *, pool_busy: bool = False) -> None:
        state = (
            {}
            if success
            else {
                "formation_planning": {
                    "key": self.key,
                    "reason": "POOL_BUSY" if pool_busy else "MODEL_CALL_FAILED",
                    "failures": self.failures + int(not pool_busy),
                }
            }
        )
        with self.store.transaction() as cur:
            cur.execute(sql.lock_add_job(), (self.owner,))
            cur.execute(sql.FINISH_PLANNING, (json_value(state), self.owner, self.token))
