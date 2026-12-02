"""Clear and delete Topics over Add's authoritative tables, and answer legacy task status.

Reads are served by the retrieval service; spaces and domains go through memos.project_dbs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_dbs.item import AddStage

from .add_attachment import reconcile_formation_plans
from .add_store import json_value, record_event, stage_name


OPEN = int(AddStage.EPISODE_OPEN)
DONE = int(AddStage.DONE)


if TYPE_CHECKING:
    from .add_legacy import LegacyArchive
    from .add_store import PostgresAddStore


class RelationalProjectView:
    def __init__(
        self,
        store: PostgresAddStore,
        legacy: LegacyArchive | None = None,
    ) -> None:
        self.store = store
        self.legacy = legacy

    def _clear_topics(self, cursor: Any, space_id: str, now: Any) -> list[str]:
        """Record clear_time, reset Formation, fail the unfinished Episodes, retire the staged
        ones and delete the Topics (entries cascade, episodes.topic_id is set NULL), then drop
        the detached Formation work aimed at them."""
        cursor.execute(
            """UPDATE spaces SET clear_time = %s, last_formation_time = NULL,
                      formation_version = formation_version + 1
               WHERE id = %s""",
            (now, space_id),
        )
        error = {"reason": "SPACE_CLEARED", "message": "Space was cleared"}
        # A worker holding one of these jobs loses its lease: its advance finds the stage moved.
        cursor.execute(
            f"""WITH pending AS (
                    SELECT episode_id, stage FROM add_jobs
                    WHERE space_id = %s AND outcome = 'pending' FOR UPDATE
                )
                UPDATE add_jobs j SET stage = {DONE}, outcome = 'failed', close_due_time = NULL,
                       next_retry_time = NULL, lease_token = NULL, lease_until = NULL,
                       update_time = %s, error = %s,
                       organize_result = CASE WHEN pending.stage = {OPEN}
                           THEN COALESCE(j.organize_result, '{{}}'::jsonb) || jsonb_build_object(
                               'close', jsonb_build_object('reason', 'space_cleared',
                                                           'at', %s::text))
                           ELSE j.organize_result END
                FROM pending WHERE j.episode_id = pending.episode_id
                RETURNING j.episode_id AS id, j.attempt, pending.stage AS previous_stage""",
            (space_id, now, json_value(error), now.isoformat()),
        )
        for row in cursor.fetchall():
            if row["previous_stage"] == OPEN:
                record_event(
                    cursor,
                    None,
                    row["id"],
                    "closed",
                    now,
                    detail={"reason": "space_cleared"},
                )
            record_event(
                cursor,
                None,
                row["id"],
                "finished",
                now,
                stage=stage_name(DONE),
                attempt=row["attempt"],
                detail={"outcome": "failed", "reason": "SPACE_CLEARED"},
            )
        cursor.execute(
            """UPDATE add_jobs SET outcome = 'skipped', update_time = %s,
                      organize_result = jsonb_set(organize_result, '{staged,status}',
                                                  '"archived"'::jsonb)
               WHERE space_id = %s AND outcome = 'staged'""",
            (now, space_id),
        )
        cursor.execute("DELETE FROM topics WHERE space_id = %s RETURNING id", (space_id,))
        removed = sorted(row["id"] for row in cursor.fetchall())
        reconcile_formation_plans(cursor, space_id)
        return removed

    def clear_space_topics(self, space_id: str) -> list[str]:
        with self.store.transaction() as cursor:
            cursor.execute(
                "SELECT clock_timestamp() AS cleared_at FROM spaces WHERE id = %s FOR UPDATE",
                (space_id,),
            )
            row = cursor.fetchone()
            if row is None:
                raise LookupError("Space 不存在")
            return self._clear_topics(cursor, space_id, row["cleared_at"])

    def delete_topics_by_id(self, topic_ids: list[str]) -> list[str]:
        """Delete topics by ID in whichever space they are; entries cascade and detached
        Formation work aimed at them is dropped. Unknown IDs are ignored. Returns the deleted
        IDs."""
        if not topic_ids:
            return []
        with self.store.transaction() as cursor:
            cursor.execute(
                "DELETE FROM topics WHERE id = ANY(%s::text[]) RETURNING id, space_id",
                (list(topic_ids),),
            )
            removed = cursor.fetchall()
            for space_id in sorted({row["space_id"] for row in removed}):
                reconcile_formation_plans(cursor, space_id)
            return sorted(row["id"] for row in removed)

    def _legacy_allowed(self, space_id: str) -> bool:
        row = self.store.read_space(space_id)
        return row is not None and row["cleared_at"] is None

    def legacy_task_status(self, task_id: str, user_id: str) -> dict[str, Any] | None:
        if self.legacy is None or task_id not in self.legacy.nodes:
            return None
        remembered = self.legacy.nodes[task_id]["metadata"].get("memory_ids") or []
        with self.store.transaction(readonly=True) as cursor:
            cursor.execute(
                """SELECT t.id FROM topics t JOIN spaces s ON s.id = t.space_id
                   WHERE s.clear_time IS NULL AND t.id = ANY(%s::text[])""",
                (remembered,),
            )
            visible = {row["id"] for row in cursor.fetchall()}
        return self.legacy.task_status(task_id, user_id, self._legacy_allowed, visible)
