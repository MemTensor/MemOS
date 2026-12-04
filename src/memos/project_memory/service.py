"""Project Space configuration and memory deletion."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_dbs.exceptions import SpaceNotFoundError
from memos.project_dbs.item import AddOutcome

from .types import Space


if TYPE_CHECKING:
    from memos.project_dbs.base import BaseProjectDB
    from memos.project_dbs.item import Space as SpaceRow

    from .add_view import RelationalProjectView


class ProjectMemoryService:
    def __init__(self, store: RelationalProjectView, project_db: BaseProjectDB):
        self.store = store
        self.project_db = project_db

    # ═════════════════════════════════ Space ═════════════════════════════════

    def create_space(
        self,
        project_id: str,
        space_name: str,
        instructions: str = "",
        domains: list[dict] | None = None,
    ) -> Space:
        """建空间，记在请求给的项目下；项目由网关鉴权后传入，建好之后不变。"""
        if not project_id or not project_id.strip():
            raise ValueError("project_id 不能为空")
        if not space_name or not space_name.strip():
            raise ValueError("space_name 不能为空")
        row, _ = self.project_db.create_space(
            project_id.strip(), space_name.strip(), instructions or None
        )
        return self._space_of(row)

    def get_space(self, space_id: str) -> Space:
        try:
            (row,) = self.project_db.assert_spaces([space_id])
        except SpaceNotFoundError as e:
            raise _space_missing(space_id) from e
        return self._space_of(row)

    def update_space(
        self, space_id: str, space_name: str | None = None, instructions: str | None = None
    ) -> None:
        name = None if space_name is None else _space_name(space_name)
        self.project_db.update_space(space_id, name, instructions)

    def delete_space(self, space_id: str) -> None:
        self.project_db.delete_space(space_id)  # 不存在的 Space 什么也不做

    @staticmethod
    def _space_of(row: SpaceRow) -> Space:
        return Space(
            space_id=row.id,
            space_name=row.space_name,
            instructions=row.instructions or "",
            project_id=row.project_id,
            create_time=row.create_time.isoformat(),
            update_time=row.update_time.isoformat(),
        )

    # ═════════════════════════════════ 删除 ══════════════════════════════════

    def delete(self, req: Any) -> dict[str, Any] | None:
        if not getattr(req, "space_id", None):
            # Topic IDs only: the topics may be in different spaces; unknown IDs are ignored.
            self.project_db.delete_topics(list(getattr(req, "memory_ids", None) or []))
            return None
        # space_id: clear the space's memory (topics and Episodes); the space stays.
        try:
            self.project_db.clear_space(req.space_id)
        except SpaceNotFoundError as e:
            raise LookupError("Space 不存在") from e
        return None

    # ═════════════════════════════════ 任务状态 ════════════════════════════════

    def task_status(self, task_id: str) -> dict[str, Any] | None:
        """get/status: the project-memory status of a Task; None when it is unknown.

        The task is looked up by task_id only; the gateway checks which project it belongs to."""
        jobs = self.project_db.get_task_jobs(task_id)
        if not jobs:
            return None
        status = min((_OUTCOME_STATUS[job.outcome] for job in jobs), key=_STATUS_PRIORITY.index)
        memory_ids = sorted({topic for job in jobs for topic in job.topic_ids or []})
        project: dict[str, Any] = {"memory_ids": memory_ids}
        if status == "failed":
            # Synchronous Add replay uses the stored error; the status API only exposes IDs.
            error = next((job.error for job in jobs if job.error), None)
            if error is not None:
                project["error"] = error.model_dump(mode="json")
        return {"task_id": task_id, "status": status, "memory_views": {"project": project}}


# ═════════════════════════════════ 参数整理 ══════════════════════════════════


def _space_missing(space_id: str) -> LookupError:
    return LookupError(f"Space 不存在：{space_id}")


def _space_name(space_name: str) -> str:
    if not space_name.strip():
        raise ValueError("space_name 不能为空")
    return space_name.strip()


# ═════════════════════════════════ 任务状态读取 ══════════════════════════════

# Open and queued Episodes remain in progress until their Add work finishes.
_OUTCOME_STATUS = {
    AddOutcome.PENDING: "in_progress",
    AddOutcome.COMMITTED: "completed",
    AddOutcome.STAGED: "completed",
    AddOutcome.SKIPPED: "completed",
    AddOutcome.FAILED: "failed",
}
# 整个任务取最急的一个：还在跑优先于失败，两者都优先于完成。
_STATUS_PRIORITY = ("in_progress", "failed", "completed")
