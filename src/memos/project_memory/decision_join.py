"""Resolve Decision replays and attach affirmative evidence to an active Decision."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import EntryStatus
from memos.project_dbs.postgres_writer import stable_entry_id

from .add_store import json_value
from .judge import ModelError
from .types import time_key


def validate_joins(
    joins: dict[str, str], changes: dict, known: dict, pending: set, pairs: set | None
) -> None:
    """Only an incoming statement can join an unchanged or newly active root."""
    for key, target in joins.items():
        if (
            key not in pending
            or not isinstance(target, str)
            or target not in known
            or target == key
        ):
            raise ModelError(f"dec.status invalid join for {key}")
        if target in pending:
            active = changes.get(target, {}).get("status") == EntryStatus.ACTIVE
        else:
            if pairs is not None and frozenset((key, target)) not in pairs:
                raise ModelError("dec.status unselected join")
            active = known[target]["status"] in (EntryStatus.ACTIVE, EntryStatus.ARCHIVED)
        if not active:
            raise ModelError("dec.status join requires a final active decision")
        # Concurrent sessions can persist the later confirmation first. Only a
        # scope change or the choice of a new root within this batch needs ordering.
        root = known[target]
        boundary = root.get("effective_time")
        if not boundary and target in pending:
            boundary = root.get("chat_time")
        if boundary and time_key(boundary) > time_key(known[key].get("chat_time")):
            raise ModelError(
                "dec.status join requires an earlier or concurrent final active decision"
            )


def _statement_key(row: dict) -> tuple | None:
    extra = row.get("extra") or {}
    sources = extra.get("sources")
    if not sources:
        return None
    source = sources[0]
    if not all(
        source.get(field) for field in ("conversation_id", "message_id", "user_ids", "quote")
    ):
        return None
    # A single quote may establish several rules, even with identical wording for
    # different subjects. Delivery-specific Episode IDs and sequence numbers vary.
    return (_source_key(source), source.get("quote"), extra.get("subject"), row["content"])


def objection_replays(rows: dict, prior: list[dict]) -> dict[str, str]:
    """Reuse a persisted objection before asking the model to judge a new delivery."""
    existing = {}
    for row in prior:
        if row["status"] == EntryStatus.CONFLICT and (identity := _statement_key(row)):
            existing.setdefault(identity, row["id"])
    if not existing:
        return {}
    stored = {row["id"] for row in prior}
    return {
        key: target
        for key, row in rows.items()
        if key not in stored and (target := existing.get(_statement_key(row)))
    }


def joined_replays(cur: Any, space: str, rows: dict) -> dict[str, str]:
    """Reuse stored IDs when Formation files confirmations or older staged rows."""
    from .add_merge import unfiled_topic_id

    # Older unfiled rows used the staging container as their ID namespace.
    # Require the same originating Episode too. Never match by text alone.
    container = unfiled_topic_id(space)
    staged = {
        stable_entry_id("decision", f"{container}:{row['draft_id']}"): key
        for key, row in rows.items()
        if row.get("topic_ids")
    }
    cur.execute(sql.REPLAYED_DECISION_IDS, (space, list(rows), list(staged)))
    replays = {}
    for stored in cur.fetchall():
        for key in stored["joined"] or ():
            if key in rows:
                replays[key] = stored["id"]
        key = staged.get(stored["id"])
        if key and rows[key]["episode_id"] == stored["episode_id"]:
            replays[key] = stored["id"]
    return replays


def _source_key(source: dict) -> tuple:
    return (
        source.get("conversation_id") or source.get("episode_id"),
        source.get("message_id"),
        tuple(source.get("user_ids") or []),
    )


def _combine(root: dict, confirmations: list[dict]) -> dict:
    extra = root["extra"]
    sources = list(extra.get("sources") or [])
    seen = {_source_key(s) for s in sources if s.get("type") != "supporting"}
    labels = dict(extra.get("user_labels") or {})
    joined = list(extra.get("joined_drafts") or [])
    # Sources and joined IDs are append-only. Prefix lengths recover earlier
    # evidence revisions without copying all historical quotes on each append.
    revisions = list(extra.get("confirmation_revisions") or [])
    revision = extra.get("confirmation_revision", 1)
    evidence = {k: list(extra.get(k) or []) for k in ("citations", "anchor_keys")}
    users, topics = list(root["user_ids"]), list(root["topic_ids"])
    for row in sorted(confirmations, key=lambda r: (time_key(r["chat_time"]), r["id"])):
        revisions.append(
            {"revision": revision, "source_count": len(sources), "joined_count": len(joined)}
        )
        revision += 1
        joined.append(row["id"])
        users.extend(row["user_ids"])
        topics.extend(row["topic_ids"])
        data = row["extra"]
        for field, values in evidence.items():
            values.extend(data.get(field) or [])
        for user, label in data["user_labels"].items():
            labels.setdefault(user, label)
        # Only the confirming member is an owner. Keep their evidence separate from the
        # original statement's supporting quotes so later replacements use the right text.
        primary, *support = data["sources"]
        key = _source_key(primary)
        if key not in seen:
            seen.add(key)
            sources.append(
                {
                    **primary,
                    "type": "confirmation",
                    "revision": revision,
                    **(
                        {"confirmed_content": data["confirmed_content"]}
                        if data.get("confirmed_content")
                        else {}
                    ),
                    "chat_time": row["chat_time"],
                    **({"supporting_sources": support} if support else {}),
                    **(
                        {"agent_citations": data["agent_citations"]}
                        if data.get("agent_citations")
                        else {}
                    ),
                }
            )
    return {
        "user_ids": list(dict.fromkeys(users)),
        "topic_ids": list(dict.fromkeys(topics)),
        "extra": {
            "sources": sources,
            "user_labels": labels,
            "joined_drafts": joined,
            "confirmation_revision": revision,
            "confirmation_revisions": revisions,
            **{field: list(dict.fromkeys(values)) for field, values in evidence.items() if values},
        },
    }


def apply_joins(
    cur: Any, space: str, joins: dict, pending: dict, active: set, changes: dict
) -> set[str]:
    """Under the Space lock, combine each root once using only verified incoming drafts."""
    from .add_merge import StaleSnapshot

    grouped = defaultdict(list)
    for key, target in joins.items():
        if key not in pending or key in changes or target in joins:
            raise StaleSnapshot("dec.status invalid joined draft")
        grouped[target].append(pending.pop(key))
    existing = grouped.keys() - pending.keys()
    # A later validated window may archive the very rule confirmed earlier.
    # Append before the retirement, never transfer the vote to its successor.
    if existing - active or any(
        changes[k]["status"] != EntryStatus.ARCHIVED for k in existing.intersection(changes)
    ):
        raise StaleSnapshot("dec.status join target no longer active")
    parents = {}
    if existing:
        cur.execute(sql.RETAINED_DECISION_PARENTS, (space, sorted(existing)))
        parents = {r["id"]: r for r in cur.fetchall()}
    affected = set()
    for target, confirmations in grouped.items():
        if target in pending:
            if changes[target]["status"] not in (EntryStatus.ACTIVE, EntryStatus.ARCHIVED):
                raise StaleSnapshot("dec.status joined an inactive draft")
            root = pending[target]
            combined = _combine(root, confirmations)
            combined["extra"] = {**root["extra"], **combined["extra"]}
            root.update(combined)
            continue
        combined = _combine(parents[target], confirmations)
        affected.update(combined["topic_ids"])
        cur.execute(
            sql.APPEND_DECISION_CONFIRMATIONS,
            (
                combined["user_ids"],
                combined["topic_ids"],
                json_value(combined["extra"]),
                space,
                target,
            ),
        )
        if cur.rowcount != 1:
            raise StaleSnapshot("dec.status lost join target")
    return affected


def confirmed(content: str, witness: str) -> bool:
    """Compare a full rule, or one exact and unique complete clause."""
    import re

    if not isinstance(witness, str) or not witness.strip():
        return False
    if content == witness:
        return True
    clauses = [s.strip() for s in re.split(r"[。；;！？!?\n]|\.(?=\s|$)", content)]
    return not witness.strip().isnumeric() and clauses.count(witness.strip()) == 1


def apply_existing_joins(
    cur: Any, space: str, batch: dict, ids: dict, scoped: dict
) -> tuple[dict, set]:
    """Independent confirmations never join the dependency graph of a queued edit."""
    from .decision_status import _read, _snapshot, apply_status, standalone_draft
    from .decision_targets import follow_target, lineage

    existing = {k: t for k, t in batch.get("joins", {}).items() if t in batch["snapshot"]}
    if not existing:
        return batch, set()
    affected = set()
    chain = lineage(cur, space, list(set(existing.values())))
    resolved = {}
    for key, source in existing.items():
        row = batch["rows"][key]
        operation = batch.get("confirmations", {}).get(key, {})
        target = (
            source if operation.get("target_mode") == "fixed" else follow_target(chain, source, row)
        )
        resolved[key] = target
    candidates = set(resolved.values()) | set(existing.values())
    prior = _read(cur, space, sorted(candidates), lock=True, selected=[])
    current = {r["id"]: r for r in prior}
    receipts = batch.setdefault("join_results", {})
    joins, updates = {}, {}
    for key, target in resolved.items():
        row = batch["rows"][key]
        operation = batch.get("confirmations", {}).get(key, {})
        witness = operation.get("confirmed_content") or batch["basis"][existing[key]]["content"]
        # A concurrent edit can invalidate the confirmation on the new head.
        # Preserve it on the revision actually seen, never on changed terms.
        for candidate in (target, existing[key]):
            old = current.get(candidate)
            if old and old["status"] in (0, 1) and confirmed(old["content"], witness):
                row["extra"]["confirmed_content"] = witness
                joins[key] = candidate
                receipts[row["draft_id"]] = [candidate]
                break
        else:
            updates[key] = standalone_draft()
            receipts[row["draft_id"]] = [key]
    part = {
        "rows": {k: batch["rows"][k] for k in existing},
        "snapshot": _snapshot(prior),
        "joins": joins,
        "updates": updates,
    }
    affected.update(apply_status(cur, space, part, ids, scoped, validated=prior))
    return {
        **batch,
        "rows": {k: r for k, r in batch["rows"].items() if k not in existing},
        "joins": {k: v for k, v in batch["joins"].items() if k not in existing},
    }, affected
