"""PostgreSQL writes of one prepared Episode result and its read projection.

Stage 4 can publish attached entry types independently. The final transaction
writes the receipt and preserves independently written Topic metadata.
`commit_changeset` runs in the caller's stage transaction, after the queue's advance_job
checked the job's lease; stored ownership, the Space clear time and source witnesses fence it.
Attached plans commit through the writer's entry lanes (design figure 15): no topics.version
check - the Topic's sources, anchors and last chat time merge as unions and the later time -
and each entry type is applied under its own savepoint, timeline only inserting under stable
ids, experiences and decisions checked against the entry row's version. An entry conflict
is reported per row so the Worker can retry the failed writes against fresh rows;
the stable ids make the retry name the same rows. The receipt records the lanes
(organize_result.lanes). Detached Formation persists its Entry receipt on its owner job for
idempotent recovery.

In-flight plans from before assignment persistence still create or update Topics, move staged
Episodes and advance Formation as part of this transaction. Their storage-generated ids are
mapped back to the plan's placeholders before publication. Both paths use the same Entry writer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.exceptions import MemOSError
from memos.project_dbs import sql
from memos.project_dbs.exceptions import (
    EntryNotFoundError,
    SpaceClearedError,
    SpaceNotFoundError,
    TopicNotFoundError,
)
from memos.project_dbs.exceptions import VersionConflictError as StorageVersionConflict
from memos.project_dbs.item import AddOutcome, TopicChangeSet, TopicUpdate
from memos.project_dbs.postgres_writer import (
    entry_content,
    refresh_topic_ranks,
    write_change_set,
    write_unfiled_entries,
)

from .add_evidence import message_witnesses, text_at
from .add_identity import MessageIndex
from .add_index import embedding_text, projection_key
from .add_layout import (
    ENTRY_FIELDS,
    aware_time,
    current_schema,
    load_commit_topics,
    load_space_topics,
    mark_topics,
    vector_values,
)
from .add_layout import topic_create as build_create
from .add_layout import topic_update as build_update
from .add_merge import StaleSnapshot, metadata_basis
from .add_store import (
    PERSISTENT_KEYS,
    json_value,
    load_episode,
    load_episode_header,
    lock_batch_jobs,
)
from .config import s4_settings
from .decision_evidence import (
    assistant_precedes,
    clean_subject,
    decision_subject,
    decision_text,
    member_support,
)
from .decision_status import apply_status
from .entry_conflicts import lock_space, snapshot_progress
from .entry_groups import fence_lanes
from .entry_progress import _failed_drafts
from .entry_quota import formation_errors
from .publication_locks import lock_publication, publish_with_fallback
from .types import time_key


if TYPE_CHECKING:
    from .add_store import PostgresAddStore


class EpisodeFenceError(MemOSError):
    """The owning Space was cleared, removed, or no longer authorizes this work."""


class DraftWitnessError(MemOSError):
    """A draft does not have the durable source witness claimed in its extraction."""


def _quote_matches(row: dict, ref: dict, quote: str) -> bool:
    text = text_at(row, ref["source_path"])
    return (
        text is not None
        and 0 <= ref["start"] < ref["end"] <= len(text)
        and text[ref["start"] : ref["end"]] == quote
    )


_MEMBER_ROLES = {"user", "member"}
_AGENT_ROLES = {"assistant", "agent"}


def _witness(
    rows: MessageIndex, ref: dict, quote: str, episode_id: str | None = None
) -> dict | None:
    candidates = [
        row
        for row in rows.by_id.get(ref.get("message_id"), [])
        if (episode_id is None or row["witness_episode_id"] == episode_id)
        and ("message_seq" not in ref or row.get("message_seq") == ref["message_seq"])
    ]
    if len(candidates) > 1:
        # Old references lack a sequence. Never guess when the same span matches twice.
        candidates = [row for row in candidates if _quote_matches(row, ref, quote)]
        if len(candidates) > 1:
            raise DraftWitnessError("Draft source is ambiguous without a message sequence")
    return candidates[0] if len(candidates) == 1 else None


def _has_adoption_witness(draft: dict, authorization: dict, rows: MessageIndex) -> bool:
    cited = [c for c in draft.get("agent_citations") or [] if isinstance(c, dict)]
    found = False
    for evidence in draft.get("evidence") or []:
        ref = evidence.get("ref") or {}
        if evidence.get("kind") == "assistant_proposal":
            if ref.get("source_path") != "/content" or ref not in (draft.get("context_refs") or []):
                return False
        elif evidence.get("kind") == "agent_citation":
            if not any(
                c.get("ref") == ref and c.get("quote") == evidence.get("quote") for c in cited
            ):
                return False
        else:
            continue
        proposal = _witness(rows, ref, evidence.get("quote"))
        if (
            proposal is None
            or not assistant_precedes(proposal, authorization)
            or not _quote_matches(proposal, ref, evidence.get("quote"))
        ):
            return False
        found = True
    return found


def _witness_rows(cursor: Any, episode: dict) -> MessageIndex:
    """Load messages and their owners for both primary and supporting quotes."""
    previous_rows = []
    previous = episode.get("previous_episode_id")
    needs_prior = any(
        d.get("origin") == "adopted"
        or any(s["episode_id"] == previous for s in d.get("supporting_sources", []))
        for d in episode["drafts"]
    )
    if previous and needs_prior and (prior := load_episode(cursor, previous)):
        if (
            prior["space_id"] != episode["space_id"]
            or prior["conversation_key"] != episode["conversation_key"]
        ):
            raise DraftWitnessError("Decision context belongs to another Space or conversation")
        previous_rows = [{**m, "witness_episode_id": previous} for m in prior["messages"]]
    current = [{**m, "witness_episode_id": episode["id"]} for m in episode["messages"]]
    return MessageIndex(current, previous_rows)


def _assert_witnesses(cursor: Any, episode: dict) -> None:
    rows = _witness_rows(cursor, episode)
    witnesses = message_witnesses(rows.current)
    for draft in episode["drafts"]:
        owner = draft.get("origin_task_id")
        refs = draft.get("source_refs") or []
        if not owner or not refs or draft.get("episode_id") != episode["id"]:
            raise DraftWitnessError("Draft missing its Episode and source witnesses")
        primary = []
        for ref in refs:
            # Timeline also stored the sequence on the draft before refs carried it.
            lookup_ref = ref
            seq = draft.get("message_seq")
            if seq is not None:
                if ref.get("message_seq", seq) != seq:
                    raise DraftWitnessError("Draft and source disagree on message sequence")
                lookup_ref = {**ref, "message_seq": seq}
            row = _witness(rows, lookup_ref, draft["quote"], episode["id"])
            if row is None or row["role"] == "system":
                raise DraftWitnessError("Draft source must be a non-system message in its Episode")
            primary.append(row)
            member = witnesses.get(row["message_id"])
            if member is None or ((member.get("origin_task_id") or member.get("task_id")) != owner):
                raise DraftWitnessError("Draft Task does not match its member witness")
            if not _quote_matches(row, ref, draft["quote"]):
                raise DraftWitnessError("Draft quote differs from the committed trajectory")
            if draft["kind"] == "decision":
                # Same reading as extraction: the member's own statement or their attachment.
                author = row.get("role_id") or row.get("origin_user_id") or row.get("user_id")
                if row["role"] not in _MEMBER_ROLES or author not in draft["authors"]:
                    raise DraftWitnessError(
                        "Decision authorization must be a member's original statement"
                    )
                for source in draft.get("supporting_sources", []):
                    context = source.get("ref") or {}
                    earlier = _witness(rows, context, source.get("quote"), source["episode_id"])
                    if (
                        not earlier
                        or context not in draft.get("context_refs", [])
                        or source
                        != member_support(
                            {**earlier, "message_id": context["message_id"]},
                            row,
                            context,
                            earlier["witness_episode_id"],
                            episode.get("conversation_id"),
                        )
                    ):
                        raise DraftWitnessError("Decision support differs from its member message")
            if draft.get("origin") == "adopted" and (
                row["role"] not in _MEMBER_ROLES
                or ref not in (draft.get("authorizing_evidence_refs") or [])
                or not _has_adoption_witness(draft, row, rows)
            ):
                raise DraftWitnessError(
                    "Adoption requires an earlier assistant proposal in the same Space and conversation"
                )
        # Optional Agent citations authorize content values, so each one is re-checked against
        # the committed trajectory like the member's own quote.
        for citation in draft.get("agent_citations") or []:
            ref = citation.get("ref") or {}
            row = _witness(rows, ref, citation.get("quote"), episode["id"])
            if (
                row is None
                or row["role"] not in _AGENT_ROLES
                or not all(assistant_precedes(row, r) for r in primary)
                or not _quote_matches(row, ref, citation.get("quote") or "")
            ):
                raise DraftWitnessError("Agent citation must quote an Agent message in its Episode")


def _check_scope(edit: dict, space: str) -> None:
    """A Topic edit stays in the Episodes' Space."""
    if edit["topic"]["space_id"] != space or not edit["episode_ids"]:
        raise EpisodeFenceError("ChangeSet Topic is outside the Episode Space")


def _failed_episodes(changes: dict, failures: list[dict]) -> set[str]:
    """Two Episodes may address the same row and have different outcomes."""
    return {
        eid
        for draft in _failed_drafts(changes, failures)
        if (eid := changes["draft_entries"][draft["draft_id"]].get("episode_id"))
    }


class OverviewProjectionChangedError(StaleSnapshot):
    """Only the sibling field of a combined Topic vector changed."""

    def __init__(self, field: str, value: str):
        super().__init__("Rebuild the Topic vector with its latest sibling field")
        self.field = field
        self.value = value


def _write_topics(
    cursor: Any, changeset: dict, scoped: dict[str, dict], accept_time: Any, key: str
) -> tuple[dict[str, str], list[str], list[dict]]:
    """Write the changeset's Topics; returns placeholder -> stored id, the created ids and the
    entries whose lane merge failed (everything else in the commit stands)."""
    space = changeset["space_id"]
    edits = sorted(changeset["topics"], key=lambda value: value["topic"]["id"])
    for edit in edits:
        _check_scope(edit, space)
    # Entries whose Episode has no Topic yet: they are written with an empty topic_ids and the
    # change set creates no Topic row for them. Their container snapshot is merge-only.
    unfiled = [edit for edit in edits if edit.get("topicless")]
    edits = [edit for edit in edits if not edit.get("topicless")]
    updates = [edit for edit in edits if edit["expected_version"] is not None]
    creates = [edit for edit in edits if edit["expected_version"] is None]
    lanes = bool(changeset.get("attachment") or unfiled)
    committed = {}
    if updates:
        # Only attached plans with a complete merge basis can use a narrow recheck.
        # Legacy plans diff against the current rows and still need all their fields.
        load = (
            load_commit_topics
            if lanes and all(e.get("basis") for e in updates)
            else load_space_topics
        )
        rows = load(cursor, space, [edit["topic"]["id"] for edit in updates])
        committed = {row["id"]: row for row in rows}
    if lanes:
        for edit in updates:
            tid = edit["topic"]["id"]
            base = committed.get(tid)
            if not base:
                raise EpisodeFenceError("Missing attached Topic")
            # A recalled Topic can carry a new vector without proposing any header text.
            # Never install that vector after a concurrent edit to any of its inputs.
            old = edit.get("basis") or edit["topic"]
            renamed = old.get("topic_name") != base.get("topic_name")
            if "metadata_basis" not in edit and (
                renamed or metadata_basis(old) != metadata_basis(base)
            ):
                edit.pop("embedding", None)
                edit["overview_done"] = True
                continue
            stale = "metadata_basis" in edit and (
                renamed or edit["metadata_basis"] != metadata_basis(base)
            )
            field = changeset.get("overview_field")
            if field and stale and not renamed:
                # Each generator owns one column. Never restore its input copy of the
                # sibling. A vector, however, belongs to the exact pair of texts.
                current = metadata_basis(base)
                stale = edit["metadata_basis"][field] != current[field]
                if not stale:
                    sibling = "topic_description" if field == "topic_summary" else "topic_summary"
                    if edit.get("embedding") is not None:
                        raise OverviewProjectionChangedError(sibling, current[sibling])
                    edit["topic"][sibling] = old[sibling] = current[sibling]
            if (
                base.get("extra", {}).get("topic_embedding_model_id")
                or base.get("embedding_model_id")
            ) and not edit.get("embedding_model_id"):
                edit.pop("embedding", None)
            if "metadata_basis" in edit and "EMBEDDING_UNAVAILABLE" in changeset.get(
                "warnings", []
            ):
                edit["metadata_failed"] = True
            missing = (
                base.get("embedding")
                and not edit.get("embedding")
                and metadata_basis(base) != metadata_basis(edit["topic"])
            )
            if stale or missing or edit.get("metadata_failed"):
                changeset.setdefault("pending_overviews", []).append(tid)
                edit.pop("embedding", None)
                edit["overview_done"] = True
    if unfiled:
        for edit in edits:
            if (
                edit["topic"]["id"] not in changeset["recalled_topic_ids"]
                or edit["episode_ids"] != [changeset["episode_id"]]
                or edit["expected_version"] is None
            ):
                raise EpisodeFenceError("Unfiled draft exceeds its recalled Topics")
    change_set = TopicChangeSet(
        space_id=space,
        accept_time=aware_time(accept_time),
        creates=[
            build_create(
                edit["topic"],
                vectors=edit.get("item_embeddings"),
                embedding=edit.get("embedding"),
            )
            for edit in creates
        ],
        updates=[_update(cursor, committed, edit, lanes=lanes) for edit in updates],
    )
    failures: list[dict] = [
        *changeset.get("early_failures", ()),
        *changeset.get("model_failures", ()),
        *changeset.get("deferred_failures", ()),
    ]
    if lanes and changeset.get("draft_entries"):
        from .entry_hot import reserved

        busy = reserved(
            cursor,
            space,
            changeset.get("write_owner") or changeset.get("episode_id"),
            changeset.get("held_entries", []),
        )
        changeset["busy_entries"] = busy
        if batch := changeset.get("decision_batch"):
            batch["busy_entries"] = busy
    if lanes:
        failures.extend(fence_lanes(cursor, changeset, updates, change_set.updates, committed))
    for edit, create in zip(creates, change_set.creates, strict=True):
        _stamp_entries(create.entries, edit.get("embedding_model_id"))
    skip_repairs = {eid for failure in failures for eid in failure["entry_ids"]}
    skip_repairs.update(e.id for u in change_set.updates for e in u.upsert_entries)
    for edit, update in zip(updates, change_set.updates, strict=True):
        if update.delete_entry_ids:
            # The storage delete removes the whole row. Unlink shared entries only
            # after the lane fence, in the same transaction as the remaining writes.
            cursor.execute(
                sql.DETACH_SHARED_ENTRIES,
                {"space": space, "topic": update.topic_id, "ids": update.delete_entry_ids},
            )
            detached = {row["id"] for row in cursor.fetchall()}
            update.delete_entry_ids = [
                eid for eid in update.delete_entry_ids if eid not in detached
            ]
        _stamp_entries(update.upsert_entries, edit.get("embedding_model_id"))
        _retain_vectors(cursor, update, edit.get("basis") or committed[update.topic_id])
        _repair_vectors(cursor, edit, committed[update.topic_id], skip_repairs, lanes=lanes)
    try:
        results = write_change_set(
            cursor,
            change_set,
            schema=current_schema(cursor),
            entry_lanes=lanes,
            failures=failures,
        )
    except (SpaceClearedError, SpaceNotFoundError) as exc:
        raise EpisodeFenceError(str(exc)) from exc
    except (StorageVersionConflict, TopicNotFoundError) as exc:
        raise StaleSnapshot(str(exc)) from exc
    except EntryNotFoundError as exc:
        raise StaleSnapshot(str(exc)) from exc
    ids = {
        edit["topic"]["id"]: result.topic_id for edit, result in zip(creates, results, strict=False)
    }
    ids.update({edit["topic"]["id"]: edit["topic"]["id"] for edit in updates})
    for edit in unfiled:
        # A staged Episode's entries: first-class rows with an empty topic_ids, written now so
        # the conclusions and lessons are readable and recallable before Formation.
        blocked_rows = {k for f in failures for k in f["entry_ids"]}
        topic = {**edit["topic"]}
        for field in ("experiences", "decisions"):
            topic[field] = [r for r in topic.get(field, []) if r["id"] not in blocked_rows]
        create = build_create(topic, vectors=edit.get("item_embeddings"))
        _stamp_entries(create.entries, edit.get("embedding_model_id"))
        write_unfiled_entries(cursor, space, create.entries, schema=current_schema(cursor))
    if batch := changeset.get("decision_batch"):
        # The ordinary writer ranked its Topics before the Space-wide changes.
        # A replacement may also retire an entry in a different Topic.
        if batch.get("grouped"):
            from .entry_groups import apply_groups

            affected = apply_groups(cursor, space, batch, ids, scoped, failures)
            for draft_id, targets in batch.get("join_results", {}).items():
                changeset["draft_entries"][draft_id]["entries"] = targets
        else:
            affected = apply_status(cursor, space, batch, ids, scoped)
        if affected:
            refresh_topic_ranks(cursor, sorted(affected), current_schema(cursor))
    blocked = set(changeset.get("pending_overviews", []))
    if "publishing" in changeset:
        blocked.update(set(ids) - set(changeset["publishing"]))
    failed_ids = {key for f in failures for key in f["entry_ids"]}
    failed_episodes = _failed_episodes(changeset, failures)
    for edit in edits:
        tid = edit["topic"]["id"]
        base = committed.get(tid, {})
        if (
            base.get("created_by_episode_id")
            and not base.get("committed_at")
            and tid not in (changeset.get("attachment") or {}).get("created_topic_ids", [])
        ):
            blocked.add(tid)
        if failed_episodes.intersection(edit["episode_ids"]):
            blocked.add(edit["topic"]["id"])
        vector = edit.get("embedding")
        model = edit.get("embedding_model_id") if vector is not None else None
        marks = {"last_commit_key": key, "embedding_model_id": model}
        if vector is not None:
            marks["topic_projection_key"] = edit.get("projection_key") or ""
        if edit["expected_version"] is None:
            marks["created_by_episode_id"] = edit["episode_ids"][0]
            marks["deliverable"] = edit["topic"].get("deliverable")
        if failures and edit.get("item_embeddings"):
            edit["item_embeddings"] = {
                k: v for k, v in edit["item_embeddings"].items() if k not in failed_ids
            }
        if lanes and edit["expected_version"] is not None:
            marks["embedding_model_id"] = _entry_vector_model(
                cursor, edit, committed[edit["topic"]["id"]]
            )
            if vector is not None:
                # The header vector was written with the entries, under the same model.
                marks["topic_embedding_model_id"] = model
        mark_topics(
            cursor,
            [ids[edit["topic"]["id"]]],
            marks,
            committed=edit["topic"]["id"] not in blocked
            and edit["topic"]["id"] not in changeset.get("recalled_topic_ids", []),
        )
    changeset["blocked_topics"] = sorted(blocked)
    # Blocking a new overview cannot undo an earlier publication. Keep the
    # actual visibility separate from the work still owed by this transaction.
    if pending := changeset.get("pending_overviews"):
        changeset["published_before_overview"] = [
            tid for tid in pending if committed.get(tid, {}).get("committed_at")
        ]
    # Formation has no final carrier receipt for the other member Episodes.
    # Record a skipped draft under its locked owner when publishing its lane.
    for eid in {
        item["episode_id"]
        for item in changeset.get("draft_entries", {}).values()
        if "rejection_reason" in item and item.get("episode_id") in scoped
    } - {changeset.get("episode_id")}:
        episode = scoped[eid]
        receipt = dict(episode["result"])
        _decision_skips(receipt, changeset, episode)
        if receipt != episode["result"]:
            cursor.execute(sql.MERGE_ORGANIZE_RESULT, (json_value({"receipt": receipt}), eid))
    created = (changeset.get("attachment") or {}).get("created_topic_ids")
    return (
        ids,
        created if created is not None else [ids[edit["topic"]["id"]] for edit in creates],
        failures,
    )


def _stamp_entries(entries: list, model: str | None) -> None:
    """Stamp actual writes after the business diff, including storage-generated IDs."""
    for entry in entries:
        if not entry.embedding or not model:
            continue
        if entry.entry_type == "decision":
            text = decision_text(
                {"subject": getattr(entry.extra, "subject", None), "content": entry.content}
            )
        else:
            text = entry_content(entry)
        key = projection_key(text, model, len(entry.embedding))
        entry.extra = entry.extra.model_copy(update={"_projection_key": key})


def _repair_vectors(cursor: Any, edit: dict, base: dict, skip: set, *, lanes: bool) -> None:
    """Backfill unchanged rows fenced by the version and content read before embedding."""
    vectors = edit.get("item_embeddings")
    model = edit.get("embedding_model_id")
    if not vectors or not model:
        return
    basis = edit.get("basis") or base
    # A same-model backfill is optional for rows outside this operation.
    # Drop a superseded repair before SQL, retaining the final row guard.
    versions = _entry_versions(base) if lanes and model == base.get("embedding_model_id") else None
    repairs = []
    for kind, field in ENTRY_FIELDS:
        for item in basis.get(field) or []:
            eid = item["id"]
            if eid in skip or eid not in vectors:
                continue
            if versions is not None and versions.get(eid) != item["row_version"]:
                continue
            text = embedding_text(kind, item, repair=True)
            vector = vectors[eid]
            repairs.append(
                {
                    "id": eid,
                    "version": item["row_version"],
                    "expected_content": item.get("content"),
                    "new_content": text if kind == "experience" else None,
                    "key": projection_key(text, model, len(vector_values(vector))),
                    "vector": vector,
                }
            )
    if repairs:
        cursor.execute(sql.SET_ENTRY_VECTORS, (json_value(repairs), base["space_id"], base["id"]))
        if cursor.rowcount != len(repairs):
            raise StaleSnapshot("Entry changed before vector repair")
        # Shared entries appear in multiple Topics. Don't compare against our own write.
        skip.update(row["id"] for row in repairs)


def _entry_vector_model(cursor: Any, edit: dict, base: dict) -> str | None:
    """Switch an Entry model only with its vectors, keeping the old overview model independent."""
    model = edit.get("embedding_model_id")
    previous = base.get("embedding_model_id")
    vectors = edit.get("item_embeddings")
    if not vectors or not model or model == previous:
        return previous
    if base.get("embedding") and "topic_embedding_model_id" not in base["extra"]:
        # The root vector's model is unknown; record it so it never inherits the newly
        # selected Entry model in the search projection.
        cursor.execute(sql.SET_VECTOR_MODEL, (previous, base["id"]))
    return model


def _retain_vectors(cursor: Any, update: TopicUpdate, basis: dict) -> None:
    """Whole-row upserts must keep a matching vector even in a mixed batch."""
    targets = {}
    for entry in update.upsert_entries:
        if entry.id and entry.embedding is None and entry.status == 0:
            targets[entry.id] = entry, entry_content(entry)
        if entry.entry_type == "decision":
            targets.update(
                {c.id: (c, c.content) for c in entry.conflicts if c.id and c.embedding is None}
            )
    if not targets:
        return
    # The version-fenced snapshot has the old subject. The SQL guard checks only content.
    subjects = {
        item["id"]: decision_subject(item)
        for item in basis.get("decisions") or []
        if item.get("id") in targets
    }
    cursor.execute(sql.RETAINED_VECTORS, (update.topic_id, list(targets)))
    for row in cursor.fetchall():
        entry, content = targets[row["id"]]
        if getattr(entry, "entry_type", None) == "decision" and (
            clean_subject(getattr(entry.extra, "subject", None)) != subjects.get(row["id"])
        ):
            continue
        if row["content"] == content:
            entry.embedding = vector_values(row["vector"])
            if row["projection_key"] and hasattr(entry, "extra"):
                entry.extra = entry.extra.model_copy(
                    update={"_projection_key": row["projection_key"]}
                )


def _entry_versions(topic: dict) -> dict:
    return {
        row["id"]: row.get("row_version")
        for _, field in ENTRY_FIELDS
        for row in topic.get(field) or []
    }


class ProjectionConflictError(StaleSnapshot):
    """Another entry publication changed the vector model of this Topic."""


def _check_projection_basis(edit: dict, basis: dict, base: dict, *, lanes: bool) -> None:
    # A shared row can change through another Topic without a header version bump.
    if not lanes and _entry_versions(base) != _entry_versions(basis):
        raise StaleSnapshot("Entry snapshot changed before commit")
    model = edit.get("embedding_model_id")
    if not model or not edit.get("item_embeddings"):
        return
    # A vector-only repair leaves the business version unchanged. Do not publish
    # an incremental batch under a different model or silently mix two rebuilds.
    if base.get("embedding_model_id") != basis.get("embedding_model_id"):
        raise ProjectionConflictError("Entry vector model changed before commit")
    if lanes and model == base.get("embedding_model_id"):
        # Upserts are fenced per entry and _retain_vectors reads the current
        # matching vector. No vector from an unrelated row is being reinstalled.
        return
    if model != base.get("embedding_model_id") and _entry_versions(base) != _entry_versions(basis):
        raise StaleSnapshot("Entry set changed during model switch")
    current = base.get("projection_keys") or {}
    for eid, key in (basis.get("projection_keys") or {}).items():
        if eid in current and current[eid] != key and eid not in edit["item_embeddings"]:
            raise StaleSnapshot("Reused projection changed before commit")


def _update(cursor: Any, committed: dict, edit: dict, *, lanes: bool = False) -> TopicUpdate:
    proposed = edit["topic"]
    base = committed.get(proposed["id"])
    if base is None:
        raise StaleSnapshot("The target Topic no longer exists")
    if not lanes and base["version"] != edit["expected_version"]:
        raise StaleSnapshot("A target Topic changed while preparing this Episode")
    if basis := edit.get("basis"):
        _check_projection_basis(edit, basis, base, lanes=lanes)
    # Both Add paths hold the target Topic. A changed overview must be regenerated
    # outside the transaction; unrelated entry writes do not invalidate this proposal.
    if not lanes and "metadata_basis" in edit and edit["metadata_basis"] != metadata_basis(base):
        raise StaleSnapshot("Topic overview changed before commit")
    vectors = edit.get("item_embeddings")
    if lanes and base.get("embedding_model_id") and not edit.get("embedding_model_id"):
        # Unknown model vectors cannot be published under the previous model name.
        vectors = None
    # Lanes diff against the snapshot the merge read: entries other commits added since are
    # neither proposed nor deleted, and replaced rows carry the version read with them.
    update = build_update(
        edit.get("basis") or base if lanes else base,
        proposed,
        vectors=vectors,
        embedding=edit.get("embedding"),
        keep_new_ids=lanes,
    )
    if lanes and edit.get("overview_done"):
        update.topic_summary = update.topic_description = update.embedding = None
    return update


def _bound_episodes(cursor: Any, changes: dict, plan: dict | None) -> dict:
    """Verify each S4 binding, reusing only rows locked in this publication transaction."""
    if not plan or plan["attachment"] != changes["attachment"]:
        raise StaleSnapshot("Entry work does not own these Stage 3 assignments")
    targets = {
        a["topic"]["id"]: sorted(ep["id"] for ep in a["episodes"]) for a in plan["assignments"]
    }
    edits = {edit["topic"]["id"]: edit for edit in changes["topics"]}
    if targets != {tid: sorted(e["episode_ids"]) for tid, e in edits.items() if tid in targets}:
        raise EpisodeFenceError("Entry work differs from the stored Topic assignments")
    # A recall moved a draft into an entry of another Topic: that Topic is written too, but
    # only for the Episodes this change set owns.
    scoped_ids = {eid for eids in targets.values() for eid in eids}
    recalled = set(changes.get("recalled_topic_ids") or [])
    for tid, edit in edits.items():
        # A shared insert is written by one Topic on behalf of the whole Episode.
        prior = {row["id"]: row for row in (edit.get("basis") or {}).get("experiences", [])}
        for row in edit["topic"].get("experiences", []):
            if row["id"] in prior or not row.get("topic_ids"):
                continue
            members = row["topic_ids"]
            if parent := prior.get(row.get("split_from")):
                # A scoped copy inherits older sources. Only the new operation
                # needs an Episode in this commit, and cannot expand the parent's scope.
                witnesses = row["sources"][len(parent.get("sources") or []) :]
                # A pinned historical edit appends its own witness without
                # changing the live card. Inherited history cannot authorize it.
                revisions = (row.get("history") or [])[len(parent.get("history") or []) :]
                witnesses.extend(r.get("source") for r in revisions if r.get("parent_revision_id"))
                if (
                    tid in members
                    and set(members) < set(parent.get("topic_ids") or [])
                    and witnesses
                    and all(
                        isinstance(s, dict) and s.get("segment_id") in scoped_ids for s in witnesses
                    )
                ):
                    continue
                raise EpisodeFenceError("Experience split exceeds its source scope")
            eid = (row.get("sources") or [{}])[0].get("segment_id")
            if tid not in members or any(eid not in targets.get(t, ()) for t in members):
                raise EpisodeFenceError("Shared experience exceeds its Episode assignments")
        if tid in targets:
            continue
        if (
            tid not in recalled
            or not edit["episode_ids"]
            or not set(edit["episode_ids"]) <= scoped_ids
        ):
            raise EpisodeFenceError("Entry work touches a Topic it was not assigned")

    present = lock_publication(cursor, changes, set(targets))
    moved = {
        update["episode_id"]
        for update in changes.get("staged_updates") or []
        if update.get("status") == "moved"
    }
    scoped = {}
    for tid, eids in targets.items():
        if tid not in present:
            raise EpisodeFenceError("An attached Topic no longer exists in this Space")
        for eid in eids:
            # Load witnesses after locking the Topics. Each binding still needs its own check.
            ep = scoped.get(eid) or load_episode(cursor, eid, lock=True)
            if ep is None or ep["space_id"] != changes["space_id"]:
                raise EpisodeFenceError("Episode no longer belongs to its assigned Topic")
            # A Formation moved a staged Episode: its Topic is bound here, with its entries
            # and its receipt.
            held = ep["topic_ids"] or []
            if tid not in held and not (not held and eid in moved):
                raise EpisodeFenceError("Episode no longer belongs to its assigned Topic")
            scoped[eid] = ep
    return scoped


def _staged_episodes(cursor: Any, changes: dict, episode: dict | None = None) -> dict[str, dict]:
    """The Episodes a changeset may touch: the carrier and every staged Episode it moves or
    ages, each still staged and unchanged since Formation read it."""
    scoped = {episode["id"]: episode} if episode else {}
    by_id = {item["episode_id"]: item for item in changes["staged_updates"]}
    for episode_id, update in sorted(by_id.items()):
        if episode_id in scoped:
            continue
        row = load_episode(cursor, episode_id, lock=True)
        if row is None or row["space_id"] != changes["space_id"] or row["outcome"] != "staged":
            raise StaleSnapshot("A staged Episode is no longer eligible for Formation")
        if time_key(row["update_time"]) != time_key(update.get("expected_updated_at")):
            raise StaleSnapshot("A staged Episode changed while preparing Formation")
        scoped[episode_id] = row
    return scoped


def _bind_episode_topics(cursor: Any, episode_ids: list[str], topic_id: str) -> None:
    """File Episodes under `topic_id`, keeping the Topics they already belong to."""
    cursor.execute(sql.BIND_EPISODES, ([topic_id], episode_ids))
    _retag_default_entries(cursor, episode_ids, topic_id)


def _retag_default_entries(cursor: Any, episode_ids: list[str], topic_id: str) -> None:
    """File a moved Episode's unfiled entries under the Topic it now belongs to.

    A staged Episode writes its conclusions and lessons with an empty `topic_ids` so they stay
    searchable; once Formation files the Episode, those rows follow it. Entries that already
    belong to a Topic are untouched (they were merged there directly).
    """
    cursor.execute(
        sql.FILE_DEFAULT_ENTRIES,
        {"topic": topic_id, "episodes": episode_ids},
    )


def _drop_unfiled_entries(cursor: Any, episode_ids: list[str]) -> None:
    """Clean up temporary rows after Formation. Space-level Decisions retain their IDs."""
    cursor.execute(sql.DROP_UNFILED_ENTRIES, {"episodes": episode_ids})


def _set_staged(
    cursor: Any, episode_id: str, staged: dict, end: AddOutcome, topic_id: str | None, now: Any
) -> None:
    """Record a staging decision as the columns add_outcome derives from: a moved Episode
    carries its Topic as receipt (committed); an archived or long-unassigned one loses its
    Drafts, so it reads skipped instead of staged, and Formation no longer lists it."""
    end = AddOutcome(end)
    if end == AddOutcome.COMMITTED and not topic_id:
        raise ValueError("A moved Episode needs its Topic")
    cursor.execute(
        sql.set_staged(skip=end == AddOutcome.SKIPPED),
        (
            now,
            topic_id if end == AddOutcome.COMMITTED else None,
            topic_id if end == AddOutcome.COMMITTED else None,
            list(PERSISTENT_KEYS),
            json_value(staged),
            episode_id,
        ),
    )
    if topic_id:
        _bind_episode_topics(cursor, [episode_id], topic_id)


def _write_staged_updates(
    cursor: Any,
    changes: dict,
    scoped: dict[str, dict],
    ids: dict[str, str],
    now: Any,
    skip: str | None = None,
) -> None:
    """Moved Episodes leave the Default Topic for their Topic (committed: the Topic is their
    receipt); archived and long-unassigned ones end skipped; the rest stay staged with their
    attempt count."""
    for update in changes["staged_updates"]:
        if update["episode_id"] == skip:
            continue
        episode = scoped[update["episode_id"]]
        target = ids.get(update.get("topic_id")) if update.get("topic_id") else None
        staged = {
            "status": update["status"],
            "reason": update.get("reason") or episode.get("staged_reason"),
            "at": (episode.get("staged_at") or now).isoformat(),
            "attempts": update["attempts"],
            "moved_to": target,
        }
        if update.get("deferred"):
            staged["deferred"] = True
        # Detached plans and their retry budget live on just one batch member.
        # Let the others find it by primary key while their receipts are pending.
        attachment = changes.get("attachment")
        if target and attachment and not skip and attachment["owner"] != episode["id"]:
            staged["formation_owner"] = attachment["owner"]
        previous = (episode.get("organize_result") or {}).get("staged") or {}
        if update["attempts"] > int(previous.get("attempts") or 0):
            staged["last_attempt_at"] = now.isoformat()
        elif previous.get("last_attempt_at"):
            staged["last_attempt_at"] = previous["last_attempt_at"]
        # A moved Episode stays staged until the carrier's S4 commits its entries and writes
        # the receipt; only then does its Topic become part of the Episode.
        end = AddOutcome.STAGED if update["status"] in ("active", "moved") else AddOutcome.SKIPPED
        _set_staged(cursor, update["episode_id"], staged, end, None, now)


def _decision_skips(receipt: dict, changes: dict, episode: dict) -> set[str]:
    """Persist terminal decisions by draft, outside the retryable entries_failed list."""
    prior = episode["result"]
    rejected = dict(prior.get("rejected_decisions", {}))
    failed = dict(prior.get("failed_decisions", {}))
    for did, item in changes.get("draft_entries", {}).items():
        if item.get("episode_id") != episode["id"] or "rejection_reason" not in item:
            continue
        if code := item.get("failure_code"):
            failed[did] = code
        else:
            rejected[did] = item["rejection_reason"]
    if rejected:
        receipt["rejected_decisions"] = rejected
    if failed:
        receipt["failed_decisions"] = failed
        receipt["warnings"] = list(dict.fromkeys([*receipt.get("warnings", []), *failed.values()]))
    return rejected.keys() | failed.keys()


def _finalize_episode(
    cursor: Any, changes: dict, episode: dict, key: str, ids: dict[str, str], created: list, now
) -> dict:
    linked = [ids[topic] for topic in changes["linked_topic_ids"]]
    receipt = {
        "episode_id": episode["id"],
        "commit_key": key,
        "outcome": "committed" if linked else "staged",
        "topic_ids": linked,
        "created_topic_ids": [ids[t] for t in changes["created_topic_ids"] if t in ids] or created,
        "warnings": list(dict.fromkeys([*episode.get("warnings", []), *changes["warnings"]])),
    }
    if not linked and changes.get("staging"):
        merged = set(episode["result"].get("merged_draft_ids", []))
        merged.update(changes.get("merged_draft_ids", []))
        if merged:
            receipt["merged_draft_ids"] = sorted(merged)
    skipped = _decision_skips(receipt, changes, episode)
    persist: dict[str, Any] = {"receipt": receipt}
    if changes.get("lanes"):
        # Which entry types were committed and which are switched off (PROJECT_MEMORY_ENTRY_TYPES).
        persist["lanes"] = changes["lanes"]
    stage = changes["staging"]
    update = next((u for u in changes["staged_updates"] if u["episode_id"] == episode["id"]), {})
    if (
        stage
        and not linked
        and skipped
        and all(d["draft_id"] in skipped for d in episode["drafts"])
    ):
        receipt["outcome"] = "skipped"
    elif stage and not linked:
        persist["staged"] = {
            "status": update.get("status", "active"),
            "reason": stage["reason"],
            "at": now.isoformat(),
            "attempts": update.get("attempts", 0),
            # A concurrent Formation can advance the Space clock past this S4 commit.
            # Only _write_staged_updates for a batch containing this Episode clears it.
            "awaiting_formation": not update,
            "moved_to": None,
        }
        if not update and "participant_topic_count" in stage:
            persist["staged"]["participant_topic_count"] = stage["participant_topic_count"]
        if persist["staged"]["status"] in ("archived", "long_unassigned"):
            receipt["outcome"] = "skipped"
    # The stage itself is the queue's (advance_job); this is the receipt. The outcome is
    # derived from the columns: Topic ids mean committed; an Episode left in the Default Topic
    # is staged with its Drafts, or skipped when it was archived and lost them.
    cursor.execute(
        sql.finalize_episode(skip=receipt["outcome"] == "skipped"),
        (
            linked,
            now,
            [k for k in PERSISTENT_KEYS if k != "topic_plan"],
            json_value(persist),
            episode["id"],
        ),
    )
    if linked:
        _bind_episode_topics(cursor, [episode["id"]], linked[0])
    return receipt


def _receipt_moved(
    cursor: Any,
    changes: dict,
    ids: dict[str, str],
    now: Any,
    skip: str | None,
    failures: list[dict] | None = None,
) -> None:
    """Publish all assigned Topics together, keeping failed Episodes' stand-ins for retry."""
    pending = _failed_episodes(changes, failures or [])
    recalled = set(changes.get("recalled_topic_ids", ()))
    destinations: dict[str, list[str]] = {}
    for edit in changes["topics"]:
        tid = edit["topic"]["id"]
        if tid in recalled:
            continue
        for eid in edit["episode_ids"]:
            if eid != skip and eid not in pending:
                destinations.setdefault(eid, []).append(ids[tid])
    for eid, topics in destinations.items():
        cursor.execute(sql.RECEIPT_MOVED, (topics, now, [eid]))
        # Formation has merged the drafts. Bind all destinations together, without
        # retagging the retained Space-wide decisions as single-Topic entries.
        _drop_unfiled_entries(cursor, [eid])
        cursor.execute(sql.BIND_EPISODES, (topics, [eid]))


def _advance_formation(cursor: Any, space: str, now: Any) -> None:
    """Record the last Formation time for this Space."""
    cursor.execute(sql.ADVANCE_FORMATION, (now, space, now))


def _settled(changes: dict) -> dict:
    """What a cleared Space publishes: nothing. The receipt carries no Topic, no lane and no
    staging, and the batch completes on the clearance rather than retrying."""
    return {
        **changes,
        "linked_topic_ids": [],
        "created_topic_ids": [],
        "warnings": [],
        "lanes": [],
        "staging": None,
        "staged_updates": [],
    }


def _fence(scope: dict | None, accepted: Any) -> None:
    if scope is None:
        raise EpisodeFenceError("Space no longer exists")
    if scope["clear_time"] is not None and scope["clear_time"] >= accepted:
        raise EpisodeFenceError("Space was cleared after this Episode was accepted")


def commit_changeset(cursor: Any, episode_id: str, changeset: dict, *, key: str) -> dict:
    """Write an Episode's prepared result in the caller's transaction (a dictionary cursor).

    The caller holds the job's lease (the queue's advance_job ran first in the transaction);
    `key` names this commit in the receipt and the Topics' last_commit_key, and a result
    already committed under it is returned as is.
    """
    space = changeset["space_id"]
    if changeset["episode_id"] != episode_id:
        raise EpisodeFenceError("ChangeSet belongs to a different Episode")
    # Lock in the same order as Space clear.
    scope = lock_space(cursor, space, episode_id, "commit", shared=True)
    if scope is None:
        raise EpisodeFenceError("Space no longer exists")
    attached = bool(changeset.get("attachment"))
    load = load_episode_header if attached else load_episode
    current = load(cursor, episode_id, lock=True)
    if current is None or current["space_id"] != space:
        raise EpisodeFenceError("Episode no longer exists in this Space")
    if current["commit_key"] == key:
        return current["result"]
    now = scope["commit_clock"]
    if scope["clear_time"] is not None and scope["clear_time"] >= current["accept_time"]:
        # The Space was cleared after this batch was accepted: nothing is published, and the
        # batch completes rather than failing against memory it no longer belongs to.
        return _finalize_episode(cursor, _settled(changeset), current, key, {}, [], now)
    _fence(scope, current["accept_time"])
    formation = changeset["formation"]
    if attached:
        scoped = _bound_episodes(cursor, changeset, current["topic_plan"])
        if episode_id not in scoped:
            # A legacy carrier can own a plan without being assigned to one of its Topics.
            carrier = load_episode(cursor, episode_id, lock=True)
            if not carrier or carrier["space_id"] != space:
                raise EpisodeFenceError("Episode no longer exists in this Space")
            scoped[episode_id] = carrier
    else:
        scoped = _staged_episodes(cursor, changeset, current)
        lock_publication(cursor, changeset, set())
    # Formation merges several Episodes: the change set is as old as the earliest.
    accepted = min((row["accept_time"] for row in scoped.values()), key=time_key)
    if scope["clear_time"] is not None and scope["clear_time"] >= accepted:
        # The Space was cleared after this batch was accepted: nothing is published, and the
        # batch completes rather than retrying against memory it no longer belongs to.
        return _finalize_episode(cursor, _settled(changeset), current, key, {}, [], now)
    for row in scoped.values():
        _fence(scope, row["accept_time"])
        _assert_witnesses(cursor, row)
    ids, created, failures = _write_topics(cursor, changeset, scoped, accepted, key)
    if attached and (failures or changeset.get("pending_overviews")):
        return _partial(
            cursor, current["topic_plan"], changeset, failures, episode_id, "topic_plan", now
        )
    if attached:
        _receipt_moved(cursor, changeset, ids, now, skip=current["id"], failures=failures)
    else:
        _write_staged_updates(cursor, changeset, scoped, ids, now, skip=current["id"])
        if formation:
            _advance_formation(cursor, space, now)
    if failures and changeset.get("merged_draft_ids"):
        failed_drafts = {d["draft_id"] for d in _failed_drafts(changeset, failures)}
        changeset["merged_draft_ids"] = [
            did for did in changeset["merged_draft_ids"] if did not in failed_drafts
        ]
    receipt = _finalize_episode(cursor, changeset, current, key, ids, created, now)
    if failures:
        # The failed entries remain in Stage 4, with the rest already committed.
        receipt["entries_failed"] = failures
        cursor.execute(
            sql.MERGE_ORGANIZE_RESULT, (json_value({"entries_failed": failures}), episode_id)
        )
    return receipt


def _partial(cursor, plan, changes, failures, owner, field, now, *, previous_hot=None):
    from .entry_hot import registration
    from .entry_progress import advance_plan

    remaining = advance_plan(plan, changes, failures)
    snapshots = snapshot_progress(remaining, changes, now.timestamp())
    payload = {field: remaining}
    if field == "formation_plan":
        payload["s4_hot"] = registration(
            changes,
            failures,
            changes.get("hot_until") or now.timestamp() + s4_settings().hot_seconds,
            previous=previous_hot,
            now=now.timestamp(),
        )
    cursor.execute(sql.MERGE_ORGANIZE_RESULT, (json_value(payload), owner))
    return {
        "topic_ids": [],
        "entries_failed": failures,
        "remaining_plan": remaining,
        **snapshots,
        "pending_overviews": changes.get("pending_overviews", []),
        "waiting_overviews": changes.get("waiting_overviews", []),
        "metadata_failed": changes.get("metadata_failed")
        or any(e.get("metadata_failed") for e in changes["topics"]),
    }


def commit_formation(store: PostgresAddStore, changeset: dict) -> dict:
    """Write a detached Formation and its receipts in one transaction."""
    return publish_with_fallback(
        changeset, lambda exclusive: _commit_formation(store, changeset, exclusive)
    )


def _commit_formation(store: PostgresAddStore, changeset: dict, exclusive: bool) -> dict:
    from .formation_run import check_formation_session

    space = changeset["space_id"]
    formation = changeset.get("formation")
    if changeset.get("episode_id") is not None or not formation:
        raise EpisodeFenceError("Space Formation needs a ChangeSet without a carrier Episode")
    with store.transaction() as cursor:
        scope = lock_space(
            cursor,
            space,
            (changeset.get("attachment") or {}).get("owner"),
            "formation",
            shared=not exclusive,
        )
        if scope is None:
            raise EpisodeFenceError("Space no longer exists")
        attachment = changeset.get("attachment")
        if attachment:
            lock_batch_jobs(cursor, space, attachment["owner"], changeset)
            owner = load_episode_header(cursor, attachment["owner"], lock=True)
            if owner is None or owner["space_id"] != space:
                raise EpisodeFenceError("Detached Formation owner no longer exists")
            _fence(scope, owner["accept_time"])
            data = owner["organize_result"]
            completed = data.get("formation_entry_receipt") or {}
            if completed.get("key") == attachment["key"]:
                return completed["result"]
            scoped = _bound_episodes(cursor, changeset, data.get("formation_plan"))
        else:
            scoped = _staged_episodes(cursor, changeset)
            if planning_owner := changeset.get("planning_owner"):
                # Waiting for a staged row may have outlived the planning lease.
                cursor.execute(
                    sql.PLANNING_HELD, (planning_owner, space, changeset["planning_token"])
                )
                if not cursor.fetchone():
                    raise StaleSnapshot("Formation planning lost ownership")
        check_formation_session(space, cur=cursor)
        now = scope["commit_clock"]
        for row in scoped.values():
            _fence(scope, row["accept_time"])
            _assert_witnesses(cursor, row)
        ids, created, failures = {}, [], []
        if changeset["topics"]:
            accepted = min((row["accept_time"] for row in scoped.values()), key=time_key)
            if not attachment:
                raise EpisodeFenceError("Formation must attach its Topics before publication")
            ids, created, failures = _write_topics(
                cursor, changeset, scoped, accepted, attachment["key"]
            )
        if attachment:
            # Recheck after the Topic and Entry waits, before replacing the
            # owner's token with a partial or final receipt.
            if data.get("formation_run"):
                token = changeset.get("formation_token")
                cursor.execute(
                    sql.FORMATION_HELD, (attachment["owner"], space, attachment["key"], token)
                )
                if not cursor.fetchone():
                    raise StaleSnapshot("Formation lost ownership")
            # Record only the affected member. A sibling can have its own
            # successful Topic even while this batch still has pending writes.
            errors = formation_errors(data["formation_plan"])
            for eid in scoped.keys() & errors.keys():
                cursor.execute(
                    sql.MERGE_ORGANIZE_RESULT, (json_value({"formation_error": errors[eid]}), eid)
                )
            # Detached Formation has no repair job. Its existing retry loop must re-read
            # stale rows before any temporary cards or receipts are removed.
            if failures or changeset.get("pending_overviews"):
                blocked = set(changeset["blocked_topics"])
                hidden = blocked.difference(changeset.get("published_before_overview", ()))
                destinations = {}
                for edit in changeset["topics"]:
                    tid = edit["topic"]["id"]
                    if tid not in changeset.get("recalled_topic_ids", []):
                        for eid in edit["episode_ids"]:
                            destinations.setdefault(eid, set()).add(tid)
                for eid, topics in destinations.items():
                    if visible := sorted(topics - hidden):
                        cursor.execute(sql.RECEIPT_MOVED, (visible, now, [eid]))
                        # A Topic ID is not a final receipt. Preserve retries and
                        # temporary entries until every assignment has succeeded.
                        partial = bool(topics & blocked)
                        cursor.execute(
                            sql.MERGE_ORGANIZE_RESULT,
                            (json_value({"formation_partial": partial}), eid),
                        )
                        if not partial:
                            _drop_unfiled_entries(cursor, [eid])
                return _partial(
                    cursor,
                    data["formation_plan"],
                    changeset,
                    failures,
                    attachment["owner"],
                    "formation_plan",
                    now,
                    previous_hot=data.get("s4_hot"),
                )
            _receipt_moved(cursor, changeset, ids, now, skip=None)
            for eid, row in scoped.items():
                if row["organize_result"].get("formation_partial"):
                    cursor.execute(
                        sql.MERGE_ORGANIZE_RESULT,
                        (json_value({"formation_partial": False}), eid),
                    )
        else:
            _write_staged_updates(cursor, changeset, scoped, ids, now)
            _advance_formation(cursor, space, now)
        result = {
            "topic_ids": sorted(set(ids.values())),
            "created_topic_ids": sorted(created),
            "moved": {
                u["episode_id"]: ids.get(u["topic_id"])
                for u in changeset["staged_updates"]
                if u["topic_id"]
            },
        }
        if failures:
            result["entries_failed"] = failures
        if attachment:
            if errors:
                result.update(reason="VERSION_CONFLICT_RETRY_EXHAUSTED", exhausted=True)
            cursor.execute(
                sql.FORMATION_RECEIPT,
                (
                    json_value(
                        {"formation_entry_receipt": {"key": attachment["key"], "result": result}}
                    ),
                    attachment["owner"],
                ),
            )
        return result
