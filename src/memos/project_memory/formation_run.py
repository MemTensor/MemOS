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
