"""Clear and delete Topics over Add's authoritative tables.

Reads are served by the retrieval service; spaces and domains go through memos.project_dbs."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.project_dbs import sql
from memos.project_dbs.item import AddStage
from memos.project_dbs.postgres_writer import forget_topics

from .add_attachment import reconcile_formation_plans
from .add_store import json_value, record_event, stage_name


OPEN = int(AddStage.EPISODE_OPEN)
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
        ones, delete the Topics, remove their links from entries and Episodes, then drop
        the detached Formation work aimed at them."""
        cursor.execute(
            sql.RESET_FORMATION,
            (now, space_id),
        )
        error = {"reason": "SPACE_CLEARED", "message": "Space was cleared"}
        # A worker holding one of these jobs loses its lease: its advance finds the stage moved.
        cursor.execute(
            sql.FAIL_PENDING_JOBS,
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
            sql.ARCHIVE_STAGED,
            (now, space_id),
        )
        cursor.execute(sql.REMOVE_SPACE_TOPICS, (space_id,))
        removed = sorted(row["id"] for row in cursor.fetchall())
        forget_topics(cursor, removed, self.store.schema_name)
        cursor.execute(sql.delete_space_entries(self.store.schema_name), (space_id,))
        reconcile_formation_plans(cursor, space_id)
        return removed

    def clear_space_topics(self, space_id: str) -> list[str]:
        with self.store.transaction() as cursor:
            schema = self.store.schema_name
            cursor.execute(sql.lock_space(schema, exclusive=True), (space_id,))
            if cursor.fetchone() is None:
                raise LookupError("Space not found")
            # Match clear_space's lock order. A timestamp in the SELECT ... FOR UPDATE
            # list can be evaluated before the wait, missing failures during it.
            cursor.execute(sql.lock_space_jobs(schema), (space_id,))
            cursor.execute(sql.CURRENT_TIME)
            return self._clear_topics(cursor, space_id, cursor.fetchone()["current_time"])

    def delete_topics_by_id(self, topic_ids: list[str]) -> list[str]:
        """Delete topics by ID in whichever space they are; entries cascade and detached
        Formation work aimed at them is dropped. Unknown IDs are ignored. Returns the deleted
        IDs."""
        if not topic_ids:
            return []
        with self.store.transaction() as cursor:
            cursor.execute(
                sql.REMOVE_TOPICS,
                (list(topic_ids),),
            )
            removed = cursor.fetchall()
            forget_topics(cursor, [row["id"] for row in removed], self.store.schema_name)
            for space_id in sorted({row["space_id"] for row in removed}):
                reconcile_formation_plans(cursor, space_id)
            return sorted(row["id"] for row in removed)
