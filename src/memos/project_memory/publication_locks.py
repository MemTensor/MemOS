"""Discover shared publication targets before locking Topics or their entries."""

from __future__ import annotations

from copy import deepcopy
from time import perf_counter
from typing import TYPE_CHECKING, Any, TypeVar

from memos.log import get_logger
from memos.project_dbs import sql

from .add_merge import StaleSnapshot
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


def _decision_dependencies(batch: dict | None) -> set[str]:
    """Include only components connected to an incoming operation, not the recall pool."""
    if not batch:
        return set()
    targets = {key for group in decision_groups(batch) for key in group}
    targets.update(edge["source"] for edge in batch.get("queued", {}).values())
    return targets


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
    splits = [
        edit
        for draft in changes.get("draft_entries", {}).values()
        for edit in draft.get("experience_actions", {}).values()
        if edit.get("destination_id")
    ]
    for edit in splits:
        topics.update(edit.get("split_topics", ()))
    decisions = _decision_dependencies(changes.get("decision_batch"))
    if decisions:
        scope = {"space": space, "ids": sorted(decisions)}
        cur.execute(sql.DECISION_WRITE_SCOPE, scope)
        for row in cur.fetchall():
            decisions.add(row["id"])
            topics.update(row["topic_ids"])
    present = set()
    if topics:
        cur.execute(sql.BOUND_TOPICS, (space, sorted(topics)))
        present = {row["id"] for row in cur.fetchall()}

    if decisions and present:
        # An earlier publisher can replace a Decision while we wait for the
        # same Topic. No Entry keys are held yet, so include those successors
        # in the ordered pass and let the normal version fence handle them.
        cur.execute(sql.DECISION_WRITE_SCOPE, scope)
        for row in cur.fetchall():
            if not topics.issuperset(row["topic_ids"]):
                raise ExpandedScopeError("Decision moved outside the locked Topics")
            decisions.add(row["id"])

    experiences = source_ids(changes)
    for draft in changes.get("draft_entries", {}).values():
        if draft.get("kind") == "experience":
            experiences.update(draft.get("entries", ()))
    experiences.update(edit["destination_id"] for edit in splits)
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
        held = {row["id"]: row["topic_ids"] for row in cur.fetchall()}
        for edit in splits:
            # Follow the row the writer will actually edit. Another transaction
            # may have created the branch and detached one of its Topics.
            membership = held.get(edit["destination_id"], held.get(edit["target_id"]))
            if membership is not None and not set(edit.get("split_topics", ())).issubset(
                present.intersection(membership)
            ):
                raise StaleSnapshot("Experience split lost an assigned Topic")
    if decisions:
        # A replacement may leave the old row's Topic array intact. A fresh
        # statement after the wait must also verify the actual successor set.
        cur.execute(sql.DECISION_WRITE_SCOPE, scope)
        for row in cur.fetchall():
            if row["id"] not in decisions or not topics.issuperset(row["topic_ids"]):
                raise ExpandedScopeError("Decision dependencies changed during publication")
    return present
