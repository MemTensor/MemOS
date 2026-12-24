"""Detached S4 ownership. Never change the completed Episode stage, error or lease."""

from __future__ import annotations

from contextlib import closing, contextmanager
from hashlib import blake2b
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from memos.log import get_logger
from memos.project_dbs import add_deadline, sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_store import json_value, load_episode, read_space
from .entry_budget import MAX_SECONDS


if TYPE_CHECKING:
    from collections.abc import Iterator

    from memos.configs.project_db import PostgresProjectDBConfig


logger = get_logger(__name__)
TIMEOUT = "ADD_STAGE_TIMEOUT"


def _budgets(
    cur: Any, space: str, members: set[str], group: str, now: float, *, replay: bool
) -> list[float]:
    """Every member keeps its own clock even when the owner changes or the batch splits."""
    cur.execute(sql.FORMATION_CLOCKS, (space, sorted(members)))
    rows = cur.fetchall()
    if len(rows) != len(members):
        raise LeaseLostError("Formation member disappeared")
    left = []
    for row in rows:
        prior = row["clock"] or {}
        current = add_deadline.resume(prior, group, now)
        if replay and not add_deadline.remaining(current, now):
            # A manual replay can reopen a timed-out operation. Ordinary force
            # scans, claims and lease takeovers never buy a fresh time budget.
            current = add_deadline.resume(
                {k: v for k, v in prior.items() if k not in ("running", "until", group)}, group, now
            )
        if current != prior:
            cur.execute(
                sql.MERGE_ORGANIZE_RESULT, (json_value({"retry_clock": current}), row["episode_id"])
            )
        left.append(add_deadline.remaining(current, now))
    return left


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
            cur.callproc("pg_try_advisory_lock", (key,))
            (acquired,) = cur.fetchone()
        try:
            yield acquired
        finally:
            if acquired:
                # Confirm release before the next caller tries the same Space.
                with conn.cursor() as cur:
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
        """Retry each assigned Episode under its own durable claim.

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
                "staged_updates": [u for u in plan["staged_updates"] if u["episode_id"] == eid],
                "attachment": {
                    "owner": eid,
                    "key": key,
                    "created_topic_ids": [
                        tid for tid in self.attachment["created_topic_ids"] if tid in targets
                    ],
                },
            }
            _plan_view(part)
            parts.append(part)
        if not parts:
            return []
        cur.execute(sql.FORMATION_RECEIPT, (json_value({}), self.owner))
        for part in parts:
            attachment = part["attachment"]
            state = {"key": attachment["key"], "failures": self.state["failures"], "records": {}}
            cur.execute(
                sql.MERGE_ORGANIZE_RESULT,
                (json_value({"formation_plan": part, "formation_run": state}), attachment["owner"]),
            )
        return parts

    def claim(self, force: bool) -> tuple[dict | None, str | None]:
        with self.store.transaction() as cur:
            scope = read_space(cur, self.space, lock=True)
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
            state = data.get("formation_run") or {}
            if state.get("key") != self.attachment["key"]:
                state = {"key": self.attachment["key"], "records": {}, "failures": 0}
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
                if state["failures"] >= 3:
                    logger.warning(
                        "Formation lease expired episode_id=%s failures=%d",
                        self.owner,
                        state["failures"],
                    )
            if state.get("terminal") and not force:
                return None, state["reason"]
            members = {ep["id"] for a in plan["assignments"] for ep in a["episodes"]} or {
                self.owner
            }
            replay = force and state.get("terminal") is True and state.get("reason") == TIMEOUT
            budgets = _budgets(cur, self.space, members, "entries", now, replay=replay)
            self.seconds = min(budgets)
            if not self.seconds:
                # Time out only the depleted members. Siblings can still publish.
                if any(budgets):
                    self.split = self._isolate(cur, plan)
                    if self.split:
                        return None, "FORMATION_SPLIT"
                state.update(reason=TIMEOUT, token=None, terminal=True)
                self._write(cur)
                logger.error(
                    "Project Add event=stage_timeout episode_id=%s stage=formation_entries",
                    self.owner,
                )
                return None, TIMEOUT
            # Lease expiry and storage outages say nothing about individual
            # inputs. Preserve their shared recovery checkpoint for manual retry.
            if (
                state["failures"] >= 2
                and not state.get("expired")
                and state.get("reason")
                in {
                    "PREPARE_FAILED",
                    "MODEL_CALL_FAILED",
                    "VERSION_CONFLICT",
                    "FORMATION_REJECTED",
                }
            ):
                self.split = self._isolate(cur, plan)
                if self.split:
                    return None, "FORMATION_SPLIT"
            state.pop("expired", None)
            state.update(
                token=self.token, terminal=False, until=now + min(self.seconds, MAX_SECONDS + 15)
            )
            self._write(cur)
            return plan, None

    def _check(self, cur: Any) -> None:
        cur.execute(sql.lock_add_job(), (self.owner,))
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

    def release(self, reason: str, *, terminal: bool = False, deferred: bool = False) -> None:
        with self.store.transaction() as cur:
            self._check(cur)
            count = self.state["failures"] + int(not deferred)
            self.state.update(reason=reason, token=None, failures=count, terminal=terminal)
            self._write(cur)


class FormationPlanning:
    """Coordinate the model call before a persisted assignment has an owner."""

    def __init__(self, store: Any, space: str, staged: list[dict], version: int):
        from .entry_checkpoint import digest

        self.store = store
        self.space = space
        self.version = version
        self.members = {ep["id"] for ep in staged}
        self.owner = staged[0]["id"]
        self.key = digest([version, sorted(ep["id"] for ep in staged)])
        self.token = str(uuid4())

    def claim(self, force: bool, *, prior: int = 0) -> str | None:
        with self.store.transaction() as cur:
            scope = read_space(cur, self.space, lock=True)
            row = load_episode(cur, self.owner, lock=True)
            if (
                not scope
                or not row
                or scope["formation_version"] != self.version
                or row["outcome"] != "staged"
            ):
                return "FORMATION_CONFLICT"
            progress = row["organize_result"].get("formation_planning") or {}
            now = scope["commit_clock"].timestamp()
            if progress.get("token") and progress["until"] > now:
                return "FORMATION_RUNNING"
            # A changed batch must not reset this owner's exhausted budget.
            self.failures = progress.get("failures", 0) + int(bool(progress.get("token")))
            self.failures = max(prior, self.failures)
            if progress.get("terminal") and not force:
                return progress["reason"]
            if self.failures >= 3 and progress.get("token"):
                logger.warning(
                    "Formation planning lease expired episode_id=%s failures=%d",
                    self.owner,
                    self.failures,
                )
            replay = (
                force and progress.get("terminal") is True and progress.get("reason") == TIMEOUT
            )
            self.seconds = min(
                _budgets(cur, self.space, self.members, "prepare", now, replay=replay)
            )
            if not self.seconds:
                if len(self.members) > 1:
                    return "FORMATION_SPLIT"
                state = {"terminal": True, "reason": TIMEOUT, "failures": self.failures}
                cur.execute(
                    sql.MERGE_ORGANIZE_RESULT,
                    (json_value({"formation_planning": state}), self.owner),
                )
                logger.error(
                    "Project Add event=stage_timeout episode_id=%s stage=formation_planning",
                    self.owner,
                )
                return TIMEOUT
            cur.execute(
                sql.MERGE_ORGANIZE_RESULT,
                (
                    json_value(
                        {
                            "formation_planning": {
                                "key": self.key,
                                "token": self.token,
                                "until": now + min(self.seconds, MAX_SECONDS + 15),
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
        from .add_merge import StaleSnapshot

        with self.store.transaction() as cur:
            read_space(cur, self.space, lock=True)
            cur.execute(sql.lock_add_job(), (self.owner,))
            cur.execute(sql.PLANNING_HELD, (self.owner, self.space, self.token))
            if not cur.fetchone():
                raise StaleSnapshot("Formation planning lost ownership")
            return attach_plan(cur, plan)

    def finish(self, success: bool, *, terminal: bool = False) -> None:
        state = (
            {}
            if success
            else {
                "formation_planning": {
                    "key": self.key,
                    "terminal": terminal,
                    "reason": "FORMATION_REJECTED" if terminal else "MODEL_CALL_FAILED",
                    "failures": self.failures + 1,
                }
            }
        )
        with self.store.transaction() as cur:
            cur.execute(sql.lock_add_job(), (self.owner,))
            cur.execute(sql.FINISH_PLANNING, (json_value(state), self.owner, self.token))
