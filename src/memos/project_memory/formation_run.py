"""Detached S4 ownership. Never change the completed Episode stage, error or lease."""

from __future__ import annotations

from typing import Any
from uuid import uuid4

from memos.project_dbs import sql
from memos.project_dbs.exceptions import LeaseLostError

from .add_store import json_value, load_episode, read_space
from .entry_budget import MAX_SECONDS


class FormationRun:
    def __init__(self, store: Any, plan: dict):
        self.store = store
        self.space = plan["space_id"]
        self.attachment = plan["attachment"]
        self.owner = self.attachment["owner"]
        self.token = str(uuid4())
        self.state: dict = {}

    def _write(self, cur: Any) -> None:
        cur.execute(
            sql.MERGE_ORGANIZE_RESULT, (json_value({"formation_run": self.state}), self.owner)
        )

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
            if state.get("token"):
                if state["until"] > now:
                    return None, "FORMATION_RUNNING"
                state.update(failures=state["failures"] + 1, reason="PREPARE_FAILED", token=None)
            if state["failures"] >= 3:
                if not force:
                    self._write(cur)
                    return None, state["reason"]
                state.update(failures=0)
            state.update(token=self.token, until=now + MAX_SECONDS + 15)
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
            self.state.update(reason=reason, token=None, failures=3 if terminal else count)
            self._write(cur)


class FormationPlanning:
    """Coordinate the model call before a persisted assignment has an owner."""

    def __init__(self, store: Any, space: str, staged: list[dict], version: int):
        from .entry_checkpoint import digest

        self.store = store
        self.space = space
        self.version = version
        self.owner = staged[0]["id"]
        self.key = digest([version, sorted(ep["id"] for ep in staged)])
        self.token = str(uuid4())

    def claim(self, force: bool) -> str | None:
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
            self.failures = (
                progress.get("failures", 0) + int(bool(progress.get("token")))
                if progress.get("key") == self.key
                else 0
            )
            if self.failures >= 3:
                if not force:
                    return "FORMATION_MODEL_UNAVAILABLE"
                self.failures = 0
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
        from .add_merge import VersionConflictError

        with self.store.transaction() as cur:
            read_space(cur, self.space, lock=True)
            cur.execute(sql.lock_add_job(), (self.owner,))
            cur.execute(sql.PLANNING_HELD, (self.owner, self.space, self.token))
            if not cur.fetchone():
                raise VersionConflictError("Formation planning lost ownership")
            return attach_plan(cur, plan)

    def finish(self, success: bool) -> None:
        state = (
            {}
            if success
            else {
                "formation_planning": {
                    "key": self.key,
                    "reason": "MODEL_CALL_FAILED",
                    "failures": self.failures + 1,
                }
            }
        )
        with self.store.transaction() as cur:
            cur.execute(sql.lock_add_job(), (self.owner,))
            cur.execute(sql.FINISH_PLANNING, (json_value(state), self.owner, self.token))
