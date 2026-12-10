"""Settings of the Add queue, read from PROJECT_MEMORY_ADD_* environment variables."""

from __future__ import annotations

import os

from dataclasses import dataclass, fields
from typing import TYPE_CHECKING


if TYPE_CHECKING:
    from memos.project_dbs.item import AddStage


@dataclass(frozen=True)
class QueueSettings:
    # PROJECT_MEMORY_ADD_WORKER: run the stage workers (and Add's timer) in this process; the
    # queue is the only Add pipeline, so it is on unless a process is meant to accept only.
    worker: bool = True
    s1_threads: int = 2  # PROJECT_MEMORY_ADD_S1_THREADS, and so on for S2-S4
    s2_threads: int = 2
    s3_threads: int = 2
    s4_threads: int = 2
    lease_seconds: int = 600  # PROJECT_MEMORY_ADD_LEASE_SECONDS: longer than any stage run
    # PROJECT_MEMORY_ADD_USER_INFLIGHT_LIMIT: how many jobs one user may hold at once, so a
    # bulk import cannot occupy every thread; 0 (default) disables the cap.
    user_inflight_limit: int = 0
    # PROJECT_MEMORY_ADD_IDLE_SECONDS / _IDLE_MAX_SECONDS: a thread with nothing to claim
    # waits this long, doubling up to the max, with +-20% jitter.
    idle_seconds: int = 1
    idle_max_seconds: int = 5

    @classmethod
    def from_env(cls) -> QueueSettings:
        values: dict[str, bool | int] = {}
        for field in fields(cls):
            name = f"PROJECT_MEMORY_ADD_{field.name.upper()}"
            raw = os.getenv(name)
            if raw is None:
                continue
            raw = raw.strip().lower()
            if isinstance(field.default, bool):
                if raw not in ("true", "false"):
                    raise ValueError(f"{name} must be true or false, got {raw!r}")
                values[field.name] = raw == "true"
            else:
                try:
                    values[field.name] = int(raw)
                except ValueError:
                    raise ValueError(f"{name} must be an integer, got {raw!r}") from None
        return cls(**values)

    def __post_init__(self) -> None:
        if min(self.s1_threads, self.s2_threads, self.s3_threads, self.s4_threads,
               self.lease_seconds, self.idle_seconds, self.idle_max_seconds) <= 0:  # fmt: skip
            raise ValueError("Project Add queue threads, lease and idle waits must be positive")
        if self.user_inflight_limit < 0:
            raise ValueError("Project Add queue user_inflight_limit must not be negative")
        if self.idle_max_seconds < self.idle_seconds:
            raise ValueError("Project Add queue idle_max_seconds must be >= idle_seconds")

    def threads(self, stage: AddStage) -> int:
        return getattr(self, f"s{int(stage)}_threads")
