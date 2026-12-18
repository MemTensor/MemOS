"""Attach affirmative member evidence to a single active Decision."""

from __future__ import annotations

from collections import defaultdict
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import EntryStatus

from .add_store import json_value
from .judge import ModelError
from .types import time_key


def validate_joins(
    raw: list, changes: dict, known: dict, pending: set, pairs: set | None
) -> dict[str, str]:
    """Only an incoming statement can join an unchanged or newly active root."""
    if not isinstance(raw, list):
        raise ModelError("dec.status joins must be an array")
    joins = {}
    for item in raw:
        if not isinstance(item, dict) or item.keys() != {"id", "target_id"}:
            raise ModelError("dec.status invalid join fields")
        key, target = item["id"], item["target_id"]
        if (
            not isinstance(key, str)
            or key not in pending
            or key in changes
            or key in joins
            or not isinstance(target, str)
            or target not in known
            or target == key
        ):
            raise ModelError("dec.status invalid or duplicate join")
        if target in pending:
            active = changes.get(target, {}).get("status") == EntryStatus.ACTIVE
        else:
            if pairs is not None and frozenset((key, target)) not in pairs:
                raise ModelError("dec.status unselected join")
            active = target not in changes and known[target]["status"] == EntryStatus.ACTIVE
        root = known[target]
        if not active or time_key(root.get("effective_time") or root.get("chat_time")) > time_key(
            known[key].get("chat_time")
        ):
            raise ModelError(
                "dec.status join requires an earlier or concurrent final active decision"
            )
        joins[key] = target
    return joins


def joined_replays(cur: Any, space: str, rows: dict) -> dict[str, str]:
    """A staged confirmation may be filed later. Resolve it to its original decision."""
    cur.execute(sql.JOINED_DECISION_IDS, (space, list(rows)))
    return {key: r["id"] for r in cur.fetchall() for key in r["joined"] if key in rows}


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
    users, topics = list(root["user_ids"]), list(root["topic_ids"])
    for row in sorted(confirmations, key=lambda r: (time_key(r["chat_time"]), r["id"])):
        joined.append(row["id"])
        users.extend(row["user_ids"])
        topics.extend(row["topic_ids"])
        data = row["extra"]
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
        "extra": {"sources": sources, "user_labels": labels, "joined_drafts": joined},
    }


def apply_joins(
    cur: Any, space: str, joins: dict, pending: dict, active: set, changes: dict
) -> set[str]:
    """Under the Space lock, combine each root once using only verified incoming drafts."""
    from .add_merge import VersionConflictError

    grouped = defaultdict(list)
    for key, target in joins.items():
        if key not in pending or key in changes or target in joins:
            raise VersionConflictError("dec.status invalid joined draft")
        grouped[target].append(pending.pop(key))
    existing = grouped.keys() - pending.keys()
    if existing - active or existing.intersection(changes):
        raise VersionConflictError("dec.status join target no longer active")
    parents = {}
    if existing:
        cur.execute(sql.RETAINED_DECISION_PARENTS, (space, sorted(existing)))
        parents = {r["id"]: r for r in cur.fetchall()}
    affected = set()
    for target, confirmations in grouped.items():
        if target in pending:
            if changes[target]["status"] != EntryStatus.ACTIVE:
                raise VersionConflictError("dec.status joined an inactive draft")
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
            raise VersionConflictError("dec.status lost join target")
    return affected
