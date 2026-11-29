"""PostgreSQL transaction for one prepared Episode result and its read projection.

New plans arrive with Stage 3's durable Topic assignments. Stage 4 publishes their Entry
changes and receipt together, preserving independently written Topic metadata. The Episode
lease, stored ownership, Topic Entry versions and source witnesses fence the transaction.
Detached Formation persists its Entry receipt on its owner job for idempotent recovery.

In-flight plans from before assignment persistence still create or update Topics, move staged
Episodes and advance Formation as part of this transaction. Their storage-generated ids are
mapped back to the plan's placeholders before publication. Both paths use the same Entry writer.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.exceptions import MemOSError
from memos.project_dbs.exceptions import (
    DomainNotFoundError,
    EntryNotFoundError,
    SpaceClearedError,
    SpaceNotFoundError,
    TopicNotFoundError,
)
from memos.project_dbs.exceptions import VersionConflictError as StorageVersionConflict
from memos.project_dbs.item import TopicChangeSet, TopicUpdate
from memos.project_dbs.postgres_writer import experience_content, write_change_set

from .add_evidence import text_at
from .add_layout import aware_time, current_schema, load_topics, mark_topics, vector_values
from .add_layout import topic_create as build_create
from .add_layout import topic_update as build_update
from .add_merge import VersionConflictError
from .add_publish import publish_topics, sync_space
from .add_store import KEEP_PERSISTENT, PERSISTENT_KEYS, json_value, load_episode, read_space
from .add_store import record_event as add_event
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


def _assistant_precedes(proposal: dict, authorization: dict) -> bool:
    # message_seq orders the whole conversation, across Episodes.
    return (
        proposal["role"] == "assistant"
        and proposal["message_seq"] < authorization["message_seq"]
        and proposal["chat_time"] <= authorization["chat_time"]
        and proposal["accept_time"] <= authorization["accept_time"]
    )


def _has_adoption_witness(draft: dict, authorization: dict, rows: dict[str, dict]) -> bool:
    for evidence in draft.get("evidence") or []:
        ref = evidence.get("ref") or {}
        if (
            evidence.get("kind") == "assistant_proposal"
            and ref in (draft.get("context_refs") or [])
            and ref.get("source_path") == "/content"
            and (proposal := rows.get(ref.get("message_id"))) is not None
            and _assistant_precedes(proposal, authorization)
            and _quote_matches(proposal, ref, evidence.get("quote"))
        ):
            return True
    return False


def _witness_rows(cursor: Any, episode: dict) -> dict[str, dict]:
    """The Episode's messages (and its predecessor's for adopted drafts) with their owner."""
    episodes = [episode]
    previous = episode.get("previous_episode_id")
    adopted = any(d.get("origin") == "adopted" for d in episode["drafts"])
    if previous and adopted and (prior := load_episode(cursor, previous)):
        episodes.append(prior)
    rows = {}
    for item in episodes:
        for message in item["messages"]:
            rows[message["message_id"]] = {**message, "witness_episode_id": item["id"]}
    return rows


def _assert_witnesses(cursor: Any, episode: dict) -> None:
    rows = _witness_rows(cursor, episode)
    turn_owners = {
        row["turn_id"]: row["origin_task_id"]
        for row in episode["messages"]
        if row["role"] == "user"
    }
    for draft in episode["drafts"]:
        owner = draft.get("origin_task_id")
        refs = draft.get("source_refs") or []
        if not owner or not refs or draft.get("episode_id") != episode["id"]:
            raise DraftWitnessError("Draft missing its Episode and source witnesses")
        for ref in refs:
            row = rows.get(ref["message_id"])
            if row is None or row["witness_episode_id"] != episode["id"] or row["role"] == "system":
                raise DraftWitnessError("Draft source must be a non-system message in its Episode")
            if turn_owners.get(row["turn_id"]) != owner:
                raise DraftWitnessError("Draft Task does not match the Turn's member message")
            if not _quote_matches(row, ref, draft["quote"]):
                raise DraftWitnessError("Draft quote differs from the committed trajectory")
            if draft["kind"] == "decision":
                author = row.get("role_id") or row["origin_user_id"]
                if row["role"] != "user" or author not in draft["authors"]:
                    raise DraftWitnessError(
                        "Decision authorization must be a member's original statement"
                    )
            if draft.get("origin") == "adopted" and (
                row["role"] != "user"
                or ref not in (draft.get("authorizing_evidence_refs") or [])
                or not _has_adoption_witness(draft, row, rows)
            ):
                raise DraftWitnessError(
                    "Adoption requires an earlier assistant proposal in the same Space and conversation"
                )


def _domain_ids(cursor: Any, space: str) -> dict[str, str]:
    cursor.execute("SELECT domain, id FROM domains WHERE space_id = %s", (space,))
    return {row["domain"]: row["id"] for row in cursor.fetchall()}


def _check_scope(edit: dict, space: str, domains: dict[str, str], scoped: dict[str, dict]) -> None:
    topic = edit["topic"]
    domain = topic.get("domain")
    if topic["space_id"] != space or not edit["episode_ids"]:
        raise EpisodeFenceError("ChangeSet Topic is outside the Episode Space")
    if not domain or any(domain not in scoped[eid]["domains"] for eid in edit["episode_ids"]):
        raise EpisodeFenceError("ChangeSet Topic is outside an Episode's domain scope")
    domain_id = domains.get(domain)
    if domain_id is None or topic.get("domain_id", domain_id) != domain_id:
        raise VersionConflictError("Prepared Topic Domain is no longer available")


def _write_topics(
    cursor: Any, changeset: dict, scoped: dict[str, dict], accept_time: Any, key: str
) -> tuple[dict[str, str], list[str]]:
    """Write the changeset's Topics; returns placeholder -> stored id and the created ids."""
    space = changeset["space_id"]
    domains = _domain_ids(cursor, space)
    edits = sorted(changeset["topics"], key=lambda value: value["topic"]["id"])
    for edit in edits:
        _check_scope(edit, space, domains, scoped)
    updates = [edit for edit in edits if edit["expected_version"] is not None]
    committed = {}
    if updates:
        rows = load_topics(
            cursor,
            "t.space_id = %s AND t.id = ANY(%s::text[])",
            (space, [edit["topic"]["id"] for edit in updates]),
        )
        committed = {row["id"]: row for row in rows}
    creates = [edit for edit in edits if edit["expected_version"] is None]
    attached = bool(changeset.get("attachment"))
    # An in-flight legacy merge can target a Topic whose next overview is already
    # owned by the background worker. Only the worker may publish that Topic's text.
    background_topics = {
        tid for tid, row in committed.items() if attached or row["extra"].get("metadata_generation")
    }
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
        updates=[
            _update(cursor, committed, edit, attached=edit["topic"]["id"] in background_topics)
            for edit in updates
        ],
    )
    try:
        results = write_change_set(cursor, change_set, schema=current_schema(cursor))
    except (SpaceClearedError, SpaceNotFoundError) as exc:
        raise EpisodeFenceError(str(exc)) from exc
    except (StorageVersionConflict, TopicNotFoundError, DomainNotFoundError) as exc:
        raise VersionConflictError(str(exc)) from exc
    except EntryNotFoundError as exc:
        raise VersionConflictError(str(exc)) from exc
    ids = {
        edit["topic"]["id"]: result.topic_id for edit, result in zip(creates, results, strict=False)
    }
    ids.update({edit["topic"]["id"]: edit["topic"]["id"] for edit in updates})
    for edit in edits:
        vector = edit.get("embedding")
        model = edit.get("embedding_model_id") if vector is not None else None
        marks = {"last_commit_key": key, "embedding_model_id": model}
        if edit["expected_version"] is None:
            marks["created_by_episode_id"] = edit["episode_ids"][0]
            marks["deliverable"] = edit["topic"].get("deliverable")
        if edit["topic"]["id"] in background_topics:
            # A metadata worker can finish before or after this transaction. Its pending
            # generation is independent; remove only the Episodes now represented by Entries.
            base = committed[edit["topic"]["id"]]
            merged = set(edit["episode_ids"])
            marks["metadata_context"] = [
                eid for eid in (base["extra"].get("metadata_context") or []) if eid not in merged
            ]
            marks["embedding_model_id"] = _entry_vector_model(cursor, edit, base)
            if not attached:
                # This old job never registered its drafts in Stage 3.
                marks["metadata_generation"] = base["extra"]["metadata_generation"] + 1
                marks["metadata_pending"] = list(
                    dict.fromkeys(
                        [*base["extra"].get("metadata_pending", []), *edit["episode_ids"]]
                    )
                )
        mark_topics(cursor, [ids[edit["topic"]["id"]]], marks)
    created = (changeset.get("attachment") or {}).get("created_topic_ids")
    return ids, created if created is not None else [ids[edit["topic"]["id"]] for edit in creates]


def entry_version(topic: dict, version: int | None = None) -> int:
    """Topic version with independent metadata-only writes subtracted."""
    version = topic["version"] if version is None else version
    return version - ((topic.get("extra") or {}).get("metadata_writes") or 0)


def _entry_vector_model(cursor: Any, edit: dict, base: dict) -> str | None:
    """Switch an Entry model only with its vectors, keeping the old overview model independent."""
    model = edit.get("embedding_model_id")
    previous = base.get("embedding_model_id")
    vectors = edit.get("item_embeddings")
    if not vectors or not model or model == previous:
        return previous
    # Unchanged Entries have storage ids and are omitted from the writer's upserts. Their
    # replacement vectors were computed in the same batch as new and changed Entries.
    cursor.execute(
        """UPDATE project_entries AS e SET embedding = v.value::vector
           FROM jsonb_each_text(%s::jsonb) v
           WHERE e.topic_id = %s AND e.id = v.key AND e.parent_decision_id IS NULL AND e.status = 0""",
        (json_value(vectors), base["id"]),
    )
    if base.get("embedding") and "topic_embedding_model_id" not in base["extra"]:
        # JSON null records a legacy root whose model is unknown; it must never inherit the
        # newly selected Entry model in the search projection.
        cursor.execute(
            """UPDATE topics SET extra = extra || jsonb_build_object('topic_embedding_model_id', %s::text)
               WHERE id = %s""",
            (previous, base["id"]),
        )
    return model


def _retain_vectors(cursor: Any, update: TopicUpdate) -> None:
    """Reuse stored vectors for provenance-only upserts when embedding is unavailable."""
    targets = {}
    for entry in update.upsert_entries:
        if entry.id and entry.embedding is None:
            content = (
                experience_content(entry.extra.card)
                if entry.entry_type == "experience"
                else entry.content
            )
            targets[entry.id] = entry, content
        if entry.entry_type == "decision":
            targets.update(
                {c.id: (c, c.content) for c in entry.conflicts if c.id and c.embedding is None}
            )
    if not targets:
        return
    cursor.execute(
        """SELECT id, content, embedding::text AS vector FROM project_entries
           WHERE topic_id = %s AND id = ANY(%s) AND embedding IS NOT NULL""",
        (update.topic_id, list(targets)),
    )
    for row in cursor.fetchall():
        entry, content = targets[row["id"]]
        if row["content"] == content:
            entry.embedding = vector_values(row["vector"])


def _update(cursor: Any, committed: dict, edit: dict, *, attached: bool) -> TopicUpdate:
    proposed = edit["topic"]
    base = committed.get(proposed["id"])
    if base is None:
        raise VersionConflictError("The target Topic no longer exists")
    expected, actual = edit["expected_version"], base["version"]
    if attached:
        expected, actual = entry_version(proposed, expected), entry_version(base)
    if actual != expected:
        raise VersionConflictError("A target Topic changed while preparing this Episode")
    vectors = edit.get("item_embeddings")
    if attached and base.get("embedding_model_id") and not edit.get("embedding_model_id"):
        # Unknown model vectors cannot be published under the previous model name.
        vectors = None
    update = build_update(
        base,
        proposed,
        vectors=vectors,
        embedding=None if attached else edit.get("embedding"),
    )
    if attached:
        if not vectors:
            _retain_vectors(cursor, update)
        update.topic_summary = None
        update.topic_description = None
    return update


def _bound_episodes(cursor: Any, changes: dict, plan: dict | None) -> dict:
    """Check that Stage 4 writes exactly the already assigned Episodes and Topics."""
    if not plan or plan["attachment"] != changes["attachment"]:
        raise VersionConflictError("Entry work does not own these Stage 3 assignments")
    targets = {
        a["topic"]["id"]: (a["topic"]["domain_id"], sorted(ep["id"] for ep in a["episodes"]))
        for a in plan["assignments"]
    }
    edits = {edit["topic"]["id"]: edit for edit in changes["topics"]}
    if targets != {
        tid: (e["topic"].get("domain_id"), sorted(e["episode_ids"])) for tid, e in edits.items()
    }:
        raise EpisodeFenceError("Entry work differs from the stored Topic assignments")

    # Stage 3 authorized a Domain ID. Its display name can change before the entries commit.
    cursor.execute(
        """SELECT t.id, t.domain_id, d.domain FROM topics t
           JOIN domains d ON d.space_id=t.space_id AND d.id=t.domain_id
           WHERE t.space_id=%s AND t.id=ANY(%s) ORDER BY t.id FOR UPDATE OF t""",
        (changes["space_id"], list(targets)),
    )
    domains = {row["id"]: row for row in cursor.fetchall()}
    scoped = {}
    for tid, (domain_id, eids) in targets.items():
        domain = domains.get(tid)
        if domain is None or domain["domain_id"] != domain_id:
            raise EpisodeFenceError("An attached Topic no longer belongs to its authorized Domain")
        if domain["domain"] != edits[tid]["topic"]["domain"]:
            raise VersionConflictError("An assigned Domain was renamed during Entry preparation")
        for eid in eids:
            ep = load_episode(cursor, eid, lock=True)
            if ep is None or ep["space_id"] != changes["space_id"] or ep["topic_id"] != tid:
                raise EpisodeFenceError("Episode no longer belongs to its assigned Topic")
            # Only the current transaction uses the refreshed name. Keep historical jobs intact.
            scoped[eid] = {**ep, "domains": [domain["domain"]]}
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
            raise VersionConflictError("A staged Episode is no longer eligible for Formation")
        if time_key(row["update_time"]) != time_key(update.get("expected_updated_at")):
            raise VersionConflictError("A staged Episode changed while preparing Formation")
        scoped[episode_id] = row
    return scoped


def _set_staged(
    cursor: Any, episode_id: str, staged: dict, outcome: str, topic_id: str | None, now: Any
) -> None:
    cursor.execute(
        f"""UPDATE add_jobs SET outcome = %s, update_time = %s,
                  organize_result = {KEEP_PERSISTENT}
                      || jsonb_build_object('staged', %s::jsonb)
            WHERE episode_id = %s""",
        (outcome, now, list(PERSISTENT_KEYS), json_value(staged), episode_id),
    )
    if topic_id:
        cursor.execute("UPDATE episodes SET topic_id = %s WHERE id = %s", (topic_id, episode_id))


def _write_staged_updates(
    cursor: Any,
    changes: dict,
    scoped: dict[str, dict],
    ids: dict[str, str],
    now: Any,
    skip: str | None = None,
) -> None:
    """Moved Episodes leave the Default Topic for their Topic (outcome committed, the task
    receipt unchanged); archived and long-unassigned ones end skipped; the rest stay staged
    with their attempt count."""
    for update in changes["staged_updates"]:
        if update["episode_id"] == skip:
            continue
        episode = scoped[update["episode_id"]]
        target = ids.get(update.get("topic_id")) if update.get("topic_id") else None
        staged = {
            "status": update["status"],
            "domain": episode.get("staged_domain"),
            "reason": update.get("reason") or episode.get("staged_reason"),
            "at": (episode.get("staged_at") or now).isoformat(),
            "attempts": update["attempts"],
            "moved_to": target,
        }
        outcome = {"active": "staged", "moved": "committed"}.get(update["status"], "skipped")
        _set_staged(cursor, update["episode_id"], staged, outcome, target, now)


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
    persist = {"receipt": receipt}
    stage = changes["staging"]
    update = next((u for u in changes["staged_updates"] if u["episode_id"] == episode["id"]), {})
    if stage and not linked:
        persist["staged"] = {
            "status": update.get("status", "active"),
            "domain": stage.get("domain"),
            "reason": stage["reason"],
            "at": now.isoformat(),
            "attempts": update.get("attempts", 0),
            "moved_to": None,
        }
        if persist["staged"]["status"] in ("archived", "long_unassigned"):
            receipt["outcome"] = "skipped"
    cursor.execute(
        f"""UPDATE add_jobs SET stage = 'done', outcome = %s, topic_ids = %s,
                  next_retry_time = NULL, update_time = %s,
                  organize_result = {KEEP_PERSISTENT} || %s::jsonb
            WHERE episode_id = %s""",
        (
            receipt["outcome"],
            linked,
            now,
            [k for k in PERSISTENT_KEYS if k != "attached_plan"],
            json_value(persist),
            episode["id"],
        ),
    )
    if linked:
        cursor.execute(
            "UPDATE episodes SET topic_id = %s WHERE id = %s", (linked[0], episode["id"])
        )
    add_event(
        cursor,
        episode["project_id"],
        episode["id"],
        "finished",
        stage="done",
        attempt=episode["attempt"],
        detail={"outcome": receipt["outcome"]},
    )
    return receipt


def _advance_formation(cursor: Any, space: str, now: Any) -> None:
    """A new Formation version; Episodes staged at or before `now` are no longer counted."""
    cursor.execute(
        """UPDATE spaces SET formation_version = formation_version + 1, last_formation_time = %s
           WHERE id = %s""",
        (now, space),
    )


def _fence(scope: dict | None, accepted: Any) -> None:
    if scope is None:
        raise EpisodeFenceError("Space no longer exists")
    if scope["clear_time"] is not None and scope["clear_time"] >= accepted:
        raise EpisodeFenceError("Space was cleared after this Episode was accepted")


def commit_changeset(
    store: PostgresAddStore,
    episode_id: str,
    attempt: int,
    changeset: dict,
    *,
    work_token: str | None = None,
) -> dict:
    """Write the prepared result once under the caller's Space gate."""
    space = changeset["space_id"]
    if changeset["episode_id"] != episode_id:
        raise EpisodeFenceError("ChangeSet belongs to a different Episode")
    key = f"{episode_id}:{attempt}"
    with store.transaction() as cursor:
        # Lock in the same order as Space clear and domain maintenance.
        scope = read_space(cursor, space, lock=True)
        if scope is None:
            raise EpisodeFenceError("Space no longer exists")
        current = load_episode(cursor, episode_id, lock=True)
        if current is None or current["space_id"] != space:
            raise EpisodeFenceError("Episode no longer exists in this Space")
        if current["commit_key"] == key:
            return current["result"]
        if (
            current["stage"] != "committing"
            or current["attempt"] != attempt
            or current["outcome"] != "pending"
        ):
            raise VersionConflictError("ChangeSet is from an inactive processing attempt")
        now = scope["commit_clock"]
        work = current["organize_result"].get("work") or {}
        expired = work.get("until") and time_key(work["until"]) <= time_key(now)
        if work_token is not None and (work_token != work.get("token") or expired):
            raise VersionConflictError("ChangeSet worker no longer owns its processing lease")
        _fence(scope, current["accept_time"])
        formation = changeset["formation"]
        attached = bool(changeset.get("attachment"))
        if formation and not attached and scope["formation_version"] != formation["version"]:
            raise VersionConflictError("Default Topic Formation changed during preparation")

        if attached:
            scoped = _bound_episodes(cursor, changeset, current["attached_plan"])
            scoped.setdefault(current["id"], current)
        else:
            scoped = _staged_episodes(cursor, changeset, current)
        for row in scoped.values():
            _fence(scope, row["accept_time"])
            _assert_witnesses(cursor, row)
        # Formation merges several Episodes: the change set is as old as the earliest.
        accepted = min((row["accept_time"] for row in scoped.values()), key=time_key)
        ids, created = _write_topics(cursor, changeset, scoped, accepted, key)
        if store.retrieval_index:
            sync_space(cursor, scope["project_id"], space)
            publish_topics(cursor, scope["project_id"], space, sorted(set(ids.values())), now)
        if not attached:
            _write_staged_updates(cursor, changeset, scoped, ids, now, skip=current["id"])
            if formation:
                _advance_formation(cursor, space, now)
        return _finalize_episode(cursor, changeset, current, key, ids, created, now)


def commit_formation(store: PostgresAddStore, changeset: dict) -> dict:
    """Write a Space-level Formation that no new Episode carries, under the Space gate."""
    space = changeset["space_id"]
    formation = changeset.get("formation")
    if changeset.get("episode_id") is not None or not formation:
        raise EpisodeFenceError("Space Formation needs a ChangeSet without a carrier Episode")
    with store.transaction() as cursor:
        scope = read_space(cursor, space, lock=True)
        if scope is None:
            raise EpisodeFenceError("Space no longer exists")
        attachment = changeset.get("attachment")
        if attachment:
            owner = load_episode(cursor, attachment["owner"], lock=True)
            if owner is None or owner["space_id"] != space:
                raise EpisodeFenceError("Detached Formation owner no longer exists")
            _fence(scope, owner["accept_time"])
            data = owner["organize_result"]
            completed = data.get("formation_entry_receipt") or {}
            if completed.get("key") == attachment["key"]:
                return completed["result"]
            scoped = _bound_episodes(cursor, changeset, data.get("formation_plan"))
        else:
            if scope["formation_version"] != formation["version"]:
                raise VersionConflictError("Default Topic Formation changed during preparation")
            scoped = _staged_episodes(cursor, changeset)
        now = scope["commit_clock"]
        for row in scoped.values():
            _fence(scope, row["accept_time"])
            _assert_witnesses(cursor, row)
        key = f"formation:{space}:{formation['version']}"
        ids, created = {}, []
        if changeset["topics"]:
            accepted = min((row["accept_time"] for row in scoped.values()), key=time_key)
            ids, created = _write_topics(cursor, changeset, scoped, accepted, key)
        if store.retrieval_index:
            sync_space(cursor, scope["project_id"], space)
            publish_topics(cursor, scope["project_id"], space, sorted(set(ids.values())), now)
        if not attachment:
            _write_staged_updates(cursor, changeset, scoped, ids, now)
            _advance_formation(cursor, space, now)
        result = {
            "formation_version": formation["version"] + 1,
            "topic_ids": sorted(set(ids.values())),
            "created_topic_ids": sorted(created),
            "moved": {
                u["episode_id"]: ids.get(u["topic_id"])
                for u in changeset["staged_updates"]
                if u["topic_id"]
            },
        }
        if attachment:
            cursor.execute(
                """UPDATE add_jobs SET organize_result = (organize_result - 'formation_plan')
                          || %s::jsonb WHERE episode_id = %s""",
                (
                    json_value(
                        {"formation_entry_receipt": {"key": attachment["key"], "result": result}}
                    ),
                    attachment["owner"],
                ),
            )
        return result
