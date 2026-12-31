"""Rebase Experience operations on locked rows. Never run models in the transaction."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.log import get_logger
from memos.project_dbs.postgres_rows import load_entries_by_id
from memos.project_dbs.postgres_writer import entry_content, tuple_cursor

from . import experience, experience_history
from .add_layout import current_schema, entry_item, entry_model
from .experience_action import MODIFICATIONS, still_applies
from .experience_scope import detach, follow_existing
from .merge_experience import _card_from, _ExperienceSnapshot
from .types import ROLE_MEMBER, Episode, ExperienceCard, Msg


if TYPE_CHECKING:
    from memos.project_dbs.item import Experience


logger = get_logger(__name__)


def _failure(did: str, edit: dict, tid: str, version: int) -> dict:
    key = edit["target_id"]
    failure = {
        "entry_ids": [key],
        "draft_ids": [did],
        "entry_type": "experience",
        "write_type": "modify",
        "topic_id": tid,
        "reason": "version_conflict",
        "roots": [key],
        "required": [key],
        "expected_version": edit["expected_version"],
        "actual_version": version,
        "experience_actions": {key: {k: v for k, v in edit.items() if k != "input"}},
    }
    if edit["expected_version"] == version:
        failure["deferred"] = True
    return failure


def _preserve_draft(did: str, edit: dict, tid: str, version: int) -> dict:
    """Retry from S2 once. This stale operation cannot attest to the new content."""
    retry = _failure(did, edit, tid, version)
    # Equal item versions can still have different revision histories. No lock wait
    # can restore the old target, so mark this operation for an independent insert.
    retry.pop("deferred", None)
    retry["experience_actions"][edit["target_id"]]["preserve_draft"] = True
    return retry


def _apply(current: ExperienceCard, target: ExperienceCard, edit: dict) -> dict:
    data = edit["input"]
    source = data["evidence"]
    incoming = ExperienceCard(
        id=data["id"],
        signal=data["signal"],
        validation=data["validation"],
        exp_status=data["exp_status"],
        time=source["chat_time"],
    )
    episode = Episode(
        id=data["episode_id"],
        space_id=target.space_id,
        topic_ids=[],
        conversation_id=data["conversation_id"],
        messages=[
            Msg(
                id=source["message_id"],
                role=ROLE_MEMBER,
                user_id=data["author"],
                text=source["content"],
                chat_time=source["chat_time"],
            )
        ],
    )
    snapshot = _ExperienceSnapshot([current], source)
    if edit["action"] == "add_opposed":
        experience.record_opposition(snapshot, episode, incoming, target)
    else:
        snapshot.apply(
            episode,
            incoming,
            edit["action"],
            target,
            edit["patch"],
            edit["reason"],
            edit.get("target_revision_id"),
        )
    return snapshot.export(current)


def _rebase(
    now: Experience,
    proposal: Experience,
    actions: list[tuple[str, dict]],
    tid: str,
    failures: list[dict],
    busy: bool,
    basis_version: int,
) -> Experience | None:
    latest = entry_item(now)
    stored_version = latest["version"]
    applied = False
    for did, edit in actions:
        current = _card_from(latest, {"space_id": now.space_id}, tid)
        target = experience_history.select(current, edit.get("target_revision_id"))
        # Pruning history may reuse an old ordinal for a different live version.
        if target is None or (
            edit.get("target_revision_id")
            and target is current
            and target.version != edit["expected_version"]
        ):
            failures.append(_preserve_draft(did, edit, tid, stored_version))
            continue
        if edit["action"] in MODIFICATIONS:
            # Siblings were prepared successively on a private snapshot. A
            # virtual version from a preceding edit is never a database fence.
            if not edit.get("target_revision_id") and (stored_version != basis_version or busy):
                failures.append(
                    _failure(did, {**edit, "expected_version": basis_version}, tid, stored_version)
                )
                continue
            if target.version != edit["expected_version"] or busy:
                failures.append(_failure(did, edit, tid, target.version))
                continue
        if edit["action"] != "add_opposed" and target is current:
            # Check the version first. Only a valid edit or independent
            # confirmation may follow its message-time target under the lock.
            source = edit["input"]["evidence"]
            target, revision = experience_history.as_of(
                current, source, edit.get("target_revision_id")
            )
            if target is None:
                failures.append(_preserve_draft(did, edit, tid, stored_version))
                continue
            edit = {**edit, "target_revision_id": revision}
        if edit["action"] not in MODIFICATIONS and not still_applies(edit, target):
            failures.append(_preserve_draft(did, edit, tid, stored_version))
            continue
        latest.update(_apply(current, target, edit))
        applied = True
        if target is not current:
            continue
        for key in ("citations", "anchor_keys"):
            if keys := edit["input"].get(key):
                latest[key] = list(dict.fromkeys([*latest.get(key, ()), *keys]))
        if locations := edit["input"].get("anchors"):
            latest["card"]["anchors"] = list(dict.fromkeys([*target.anchors, *locations]))[
                : experience.MAX_ANCHORS
            ]
    if not applied:
        return None
    # The storage writer checks its own row version. We already hold that row.
    result = entry_model("experience", latest, now.chat_time)
    if entry_content(result) == entry_content(proposal):
        result.embedding = proposal.embedding
    return result


def fence_experiences(
    cur: Any,
    changes: dict,
    held: dict,
    operations: dict,
    updates: list,
) -> tuple[set[str], list[dict]]:
    """Validate each action, not the batch that happened to select it."""
    actions = {}
    splits = {}
    for did, item in changes.get("draft_entries", {}).items():
        for key, edit in item.get("experience_actions", {}).items():
            if destination := edit.get("destination_id"):
                if destination in held:
                    follow_existing(item, edit, destination)
                else:
                    splits[destination] = key, edit["split_topics"]
                key = destination
            actions.setdefault(key, []).append((did, edit))
    if not actions:
        return set(), []
    managed = set()
    blocked = set()
    refresh = set()
    for key in actions.keys() & operations.keys():
        tid, basis = operations[key]
        source = splits[key][0] if key in splits else key
        if not basis and source not in held and source in operations:
            # An earlier draft in this same commit created the target.
            continue
        row = held.get(source)
        managed.add(key)
        if (
            not row
            or row["space_id"] != changes["space_id"]
            or row["entry_type"] != "experience"
            or tid not in row["topic_ids"]
        ):
            # A vanished target is never resurrected as an insert.
            logger.info("Missing experience action target=%s topic=%s", key, tid)
            blocked.add(key)
        elif (
            not basis
            or row["version"] != basis[1].get("row_version", 1)
            or (
                row.get("item_version") is not None
                and int(row["item_version"]) != actions[key][0][1]["expected_version"]
            )
            or f"experience:{key}" in changes.get("busy_entries", ())
        ):
            refresh.add(key)
    failures = []
    if not blocked and not refresh:
        return managed, failures
    current = {}
    if refresh:
        with tuple_cursor(cur) as reader:
            keys = {splits[key][0] if key in splits else key for key in refresh}
            current = load_entries_by_id(reader, sorted(keys), schema=current_schema(cur))
    for update in updates:
        entries = []
        for entry in update.upsert_entries:
            key = entry.id
            if key in blocked:
                continue
            if key in refresh:
                source = splits[key][0] if key in splits else key
                busy = f"experience:{source}" in changes.get("busy_entries", ())
                basis = operations[key][1]
                initial = (
                    int(basis[1].get("version", 1))
                    if basis
                    else actions[key][0][1]["expected_version"]
                )
                entry = _rebase(
                    current[source], entry, actions[key], update.topic_id, failures, busy, initial
                )
                if entry is None:
                    continue
                if key in splits:
                    detach(cur, held[source], entry, key, splits[key][1])
            entries.append(entry)
        update.upsert_entries = entries
    for update in updates:
        for entry in update.upsert_entries:
            if entry.id in managed and entry.id in held:
                entry.version = held[entry.id]["version"]
    return managed, failures
