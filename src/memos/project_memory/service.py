"""Project Space configuration and memory deletion."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_dbs import sql
from memos.project_dbs.exceptions import SpaceNotFoundError
from memos.project_dbs.item import AddStage

from .add_metrics import task_metrics
from .add_status import task_result
from .types import EvalEpisodeStatus, EvalTaskStatus, Space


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
    ) -> Space:
        """Create a Space permanently bound to the project authenticated by the gateway."""
        if not project_id or not project_id.strip():
            raise ValueError("project_id must not be empty")
        if not space_name or not space_name.strip():
            raise ValueError("space_name must not be empty")
        row = self.project_db.create_space(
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
        self.project_db.delete_space(space_id)  # A missing Space is a no-op.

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

    # ═════════════════════════════════ Deletion ══════════════════════════════════

    def delete(self, req: Any) -> dict[str, Any] | None:
        if not getattr(req, "space_id", None):
            # Topic IDs only: the topics may be in different spaces; unknown IDs are ignored.
            self.project_db.delete_topics(list(getattr(req, "memory_ids", None) or []))
            return None
        # space_id: clear the space's memory (topics and Episodes); the space stays.
        try:
            self.project_db.clear_space(req.space_id)
        except SpaceNotFoundError as e:
            raise LookupError("Space not found") from e
        return None

    # ═════════════════════════════════ Task status ════════════════════════════════

    def eval_task_status(self, task_id: str) -> EvalTaskStatus:
        """Read all stages in one snapshot without the Add receipt or usage calculations."""
        jobs = self.project_db.get_task_jobs(task_id)
        if not jobs:
            raise LookupError(f"Task {task_id} not found")
        return EvalTaskStatus(
            task_id=task_id,
            episodes=[
                EvalEpisodeStatus(episode_id=job.episode_id, stage=job.stage) for job in jobs
            ],
        )

    def task_status(self, task_id: str) -> dict[str, Any] | None:
        """get/status: the project-memory status of a Task; None when it is unknown.

        The task is looked up by task_id only; the gateway checks which project it belongs to."""
        jobs = self.project_db.get_task_jobs(task_id)
        if not jobs:
            return None
        # The Task's still-open messages, counted from the stored rows: message_seq may have
        # holes (system messages take no row), so an integer span would overcount.
        open_spans = [
            (job.space_id, job.conversation_key, *span)
            for job in jobs
            if job.stage == AddStage.EPISODE_OPEN and (span := _task_range(job, task_id))
        ]
        with self.store.transaction(readonly=True) as cursor:
            open_messages = _open_message_count(cursor, open_spans)
            status, memory_ids, error = task_result(cursor, jobs)
            metrics = task_metrics(cursor, None, task_id, None)
        project: dict[str, Any] = {
            "memory_ids": memory_ids,
            "open_episode_messages": open_messages,
            # Timing and attributed model usage; completed_at stays null while an Episode is open.
            "metrics": metrics,
        }
        if error:
            project["error"] = error
        # This Task's receipt: every committed Topic is an update of the project view (Add never
        # creates a personal-memory counter here, and deleting is a Space-level action).
        views = {"added": 0, "updated": len(memory_ids), "deleted": 0, "project": project}
        return {"task_id": task_id, "status": status, "memory_views": views}


# ═════════════════════════════════ Parameter normalization ══════════════════════════════════


def _space_missing(space_id: str) -> LookupError:
    return LookupError(f"Space not found: {space_id}")


def _space_name(space_name: str) -> str:
    if not space_name.strip():
        raise ValueError("space_name must not be empty")
    return space_name.strip()


# ═════════════════════════════════ Read task status ══════════════════════════════


def _task_range(job: Any, task_id: str) -> list[int] | None:
    """The Task's message_seq range in this Episode (organize_result.task_ranges)."""
    organize = job.organize_result.model_dump(mode="json") if job.organize_result else {}
    return (organize.get("task_ranges") or {}).get(task_id)


def _open_message_count(cursor: Any, spans: list[tuple[str, str, int, int]]) -> int:
    """Stored messages inside these (space, conversation, seq range) spans.

    message_seq may have holes (a system message takes a seq but no row), so the count comes
    from the messages table; a message accepted into several Spaces counts once."""
    if not spans:
        return 0
    params = [value for span in spans for value in span]
    cursor.execute(sql.open_message_count(len(spans)), params)
    return int(cursor.fetchone()["total"])
