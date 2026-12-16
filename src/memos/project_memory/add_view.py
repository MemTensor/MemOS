"""Clear and delete Topics over Add's authoritative tables.

Reads are served by the retrieval service; spaces and domains go through memos.project_dbs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_dbs.item import AddStage
from memos.project_dbs.postgres_writer import forget_topics

from .add_attachment import reconcile_formation_plans
from .add_store import json_value, record_event, stage_name, staged_jobs


OPEN = int(AddStage.EPISODE_OPEN)
ORGANIZE_ENTRIES = int(AddStage.ORGANIZE_ENTRIES)
FAILED = int(AddStage.FAILED)


if TYPE_CHECKING:
    from .add_store import PostgresAddStore


class RelationalProjectView:
    def __init__(self, store: PostgresAddStore) -> None:
        self.store = store

    def transaction(self, *, readonly: bool = False) -> Any:
        """The Add store's transaction, for reads that join Add's rows with project_entries."""
        return self.store.transaction(readonly=readonly)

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
                    WHERE space_id = %s AND stage BETWEEN {OPEN} AND {ORGANIZE_ENTRIES}
                    FOR UPDATE
                )
                UPDATE add_jobs j SET stage = {FAILED}, failed_stage = pending.stage,
                       close_due_time = NULL,
                       next_retry_time = NULL, lease_token = NULL, lease_until = NULL,
                       update_time = %s,
                       error = %s::jsonb,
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
                stage=stage_name(FAILED),
                attempt=row["attempt"],
                detail={"outcome": "failed", "reason": "SPACE_CLEARED"},
            )
        # Archived staged Episodes lose their Drafts (skipped, not staged); Formation no
        # longer lists them, and the Topics they waited for are being deleted.
        cursor.execute(
            f"""UPDATE add_jobs SET drafts = '[]'::JSONB, update_time = %s,
                      organize_result = jsonb_set(organize_result, '{{staged,status}}',
                                                  '"archived"'::jsonb)
               WHERE space_id = %s AND {staged_jobs()}""",
            (now, space_id),
        )
        cursor.execute("DELETE FROM topics WHERE space_id = %s RETURNING id", (space_id,))
        removed = sorted(row["id"] for row in cursor.fetchall())
        forget_topics(cursor, removed, self.store.schema_name)
        cursor.execute("DELETE FROM project_entries WHERE space_id = %s", (space_id,))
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
            forget_topics(cursor, [row["id"] for row in removed], self.store.schema_name)
            for space_id in sorted({row["space_id"] for row in removed}):
                reconcile_formation_plans(cursor, space_id)
            return sorted(row["id"] for row in removed)
