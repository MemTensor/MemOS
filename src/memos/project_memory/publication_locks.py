"""Discover shared publication targets before locking Topics or their entries."""

from __future__ import annotations

from typing import Any

from memos.project_dbs import sql

from .decision_targets import lineage
from .entry_groups import decision_groups
from .entry_hot import lock_targets
from .experience_scope import source_ids


def _decision_dependencies(cur: Any, space: str, batch: dict | None) -> set[str]:
    """Include only components connected to an incoming operation, not the recall pool."""
    if not batch:
        return set()
    targets = {key for group in decision_groups(batch) for key in group}
    targets.update(edge["source"] for edge in batch.get("queued", {}).values())
    existing = targets - (batch["rows"].keys() - batch["snapshot"].keys())
    if existing:
        # A replacement can move the root between model preparation and publication.
        existing.update(lineage(cur, space, sorted(existing)))
    return targets | existing


def lock_publication(cur: Any, changes: dict, assigned: set[str]) -> set[str]:
    """Jobs are held by the caller. Lock the union once, in Topic then Entry ID order.

    A Decision can rank Topics other than the one that supplied the draft. Taking
    the assigned Topics first and the others after the Entry would invert two
    publications of the same Decision from opposite Topics.
    """
    space = changes["space_id"]
    topics = assigned | {
        edit["topic"]["id"]
        for edit in changes["topics"]
        if not edit.get("topicless") and edit["expected_version"] is not None
    }
    decisions = _decision_dependencies(cur, space, changes.get("decision_batch"))
    if decisions:
        cur.execute(sql.DECISION_WRITE_SCOPE, (space, sorted(decisions), sorted(decisions)))
        for row in cur.fetchall():
            decisions.add(row["id"])
            topics.update(row["topic_ids"])
    present = set()
    if topics:
        cur.execute(sql.BOUND_TOPICS, (space, sorted(topics)))
        present = {row["id"] for row in cur.fetchall()}

    experiences = source_ids(changes)
    for draft in changes.get("draft_entries", {}).values():
        if draft.get("kind") == "experience":
            experiences.update(draft.get("entries", ()))
    if decisions or experiences:
        # Match hot-queue elections even for an as-yet absent destination row.
        lock_targets(
            cur,
            space,
            [
                *(f"decision:{key}" for key in decisions),
                *(f"experience:{key}" for key in experiences),
            ],
        )
    entries = decisions | experiences
    for edit in changes["topics"]:
        entries.update(edit.get("item_embeddings") or ())
    if entries:
        cur.execute(sql.LOCK_PUBLICATION_ENTRIES, (space, sorted(entries)))
    return present
