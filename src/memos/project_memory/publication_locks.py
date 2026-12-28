"""Discover shared publication targets before locking Topics or their entries."""

from __future__ import annotations

from copy import deepcopy
from time import perf_counter
from typing import TYPE_CHECKING, Any, TypeVar

from memos.log import get_logger
from memos.project_dbs import sql

from .add_merge import StaleSnapshot
from .decision_targets import lineage
from .entry_groups import decision_groups
from .entry_hot import lock_targets
from .experience_scope import source_ids


if TYPE_CHECKING:
    from collections.abc import Callable


logger = get_logger(__name__)
_T = TypeVar("_T")


class ExpandedScopeError(StaleSnapshot):
    """A Decision moved to an additional Topic while the ordered locks were pending."""


def publish_with_fallback(changes: dict, write: Callable[[bool], _T]) -> _T:
    """Retry one rolled-back transaction only. Model work stays outside both attempts.

    Legacy ungrouped judgments can read and modify the entire active Decision set.
    They require the old exclusion from the outset, before locking even the owner.
    """
    batch = changes.get("decision_batch")
    if batch and not batch.get("grouped"):
        reason = "legacy_batch"
    else:
        # Publication annotates drafts, consumes deferred groups and merges progress
        # in place. Keep a clean input outside the transaction for a possible retry.
        before = deepcopy(changes)
        try:
            return write(False)
        except Exception as exc:
            if isinstance(exc, ExpandedScopeError):
                reason = "scope_changed"
            elif getattr(exc, "pgcode", None) == "40P01":
                reason = "deadlock"
            else:
                raise
        changes.clear()
        changes.update(before)
    start = perf_counter()
    try:
        return write(True)
    finally:
        logger.warning(
            "s4_space_fallback space_id=%s reason=%s elapsed_ms=%s",
            changes.get("space_id"),
            reason,
            round((perf_counter() - start) * 1000),
        )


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
            experiences.update(
                target
                for edit in draft.get("experience_actions", {}).values()
                if (target := edit.get("destination_id"))
            )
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
        for row in cur.fetchall():
            if row["id"] in decisions and not topics.issuperset(row["topic_ids"]):
                raise ExpandedScopeError("Decision membership changed during publication")
    return present
