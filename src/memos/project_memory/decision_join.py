"""Resolve Decision replays and attach affirmative evidence to a Decision or objection."""

from __future__ import annotations

import re

from collections import defaultdict
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import EntryStatus
from memos.project_dbs.postgres_writer import stable_entry_id

from ._input_language import INPUT_PATTERNS
from .add_store import json_value
from .decision_targets import decision_time
from .judge import ModelError
from .types import time_key


class JoinPlanError(ModelError):
    """The proposed confirmation needs a different action from the judge."""


def _surviving_root(target: str, changes: dict, known: dict, pending: set) -> bool:
    """Project this family only. A join consumes its draft and cannot be a successor."""
    row = changes.get(target, {}) if target in pending else known[target]
    if row.get("status") == EntryStatus.CONFLICT:
        # A vote remains a vote. Only its own live parent can anchor the join.
        owner = row.get("target_id") if target in pending else row.get("parent_decision_id")
        if target not in pending and target in changes:
            return False
        if owner in pending:
            return changes.get(owner, {}).get("status") == EntryStatus.ACTIVE
        return owner not in changes and known.get(owner, {}).get("status") == EntryStatus.ACTIVE
    if target in pending:
        return row.get("status") == EntryStatus.ACTIVE
    # A fixed confirmation can cite history, and a simultaneous edit can
    # retire the confirmed revision. Its owner must still have a live head.
    owner = row.get("parent_decision_id") if row["status"] == EntryStatus.ARCHIVED else target
    if known.get(owner, {}).get("status") != EntryStatus.ACTIVE or owner in pending:
        return False
    if owner not in changes:
        return True
    successor = changes[owner].get("target_id")
    return successor in pending and changes.get(successor, {}).get("status") == EntryStatus.ACTIVE


def _single_duration(row: dict) -> str | None:
    """Leave mixed values, dates and references to the judge."""
    values = re.findall(INPUT_PATTERNS["literal"], row.get("content") or "")
    if len(values) == 1 and re.fullmatch(INPUT_PATTERNS["duration"], values[0]):
        return values[0]
    return None


def validate_joins(
    joins: dict[str, str], changes: dict, known: dict, pending: set, pairs: set | None
) -> None:
    """Confirm an existing position only if its family retains an active decision."""
    for key, target in joins.items():
        if key not in pending or not isinstance(target, str) or target not in known:
            raise ModelError(f"dec.status invalid join for {key}")
        if not _surviving_root(target, changes, known, pending):
            raise JoinPlanError(
                f"dec.status join for {key} requires a final active decision. "
                "Use overwrite for a complete ruling. Join an open objection only "
                "if its parent stays active. For a new rule, create one active decision."
            )
        if target not in pending and pairs is not None and frozenset((key, target)) not in pairs:
            raise ModelError("dec.status unselected join")
        if (incoming := _single_duration(known[key])) and (
            prior := _single_duration(known[target])
        ):
            from .extract.soft import unsupported_values

            if unsupported_values(incoming, prior, space_decision=True):
                raise JoinPlanError(
                    f"dec.status join for {key} would confirm a different duration. "
                    "Use overwrite for a complete ruling or conflict for an unresolved difference."
                )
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
    if not sources and extra.get("source"):
        sources.append(extra["source"])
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
    cur: Any, space: str, joins: dict, pending: dict, eligible: dict, changes: dict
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
    if existing - eligible.keys() or any(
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
            if changes[target]["status"] not in (
                EntryStatus.ACTIVE,
                EntryStatus.ARCHIVED,
                EntryStatus.CONFLICT,
            ):
                raise StaleSnapshot("dec.status joined an inactive draft")
            root = pending[target]
            combined = _combine(root, confirmations)
            combined["extra"] = {**root["extra"], **combined["extra"]}
            root.update(combined)
            continue
        combined = _combine(parents[target], confirmations)
        # A different member may withdraw in this same transaction.
        if eligible[target]["status"] == EntryStatus.CONFLICT:
            eligible[target]["user_ids"] = combined["user_ids"]
            eligible[target]["extra"].update(combined["extra"])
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
    if not isinstance(witness, str) or not witness.strip():
        return False
    if content == witness:
        return True
    clauses = [s.strip() for s in re.split(r"[。；;！？!?\n]|\.(?=\s|$)", content)]
    return not witness.strip().isnumeric() and clauses.count(witness.strip()) == 1


def continue_objection(cur: Any, space: str, vote: dict, leaving: list[str]) -> None:
    """Archive the original group intact and carry forward only continuing supporters."""
    from .add_merge import StaleSnapshot

    remaining = [user for user in vote["user_ids"] if user not in leaving]
    if not remaining:
        return
    # The original row owns its delivery IDs and complete confirmation history.
    # The continuing vote must not claim those IDs again on Formation replay.
    extra = vote["extra"]
    sources = []
    for source in extra.get("sources", []):
        if source.get("type") == "supporting":
            continue
        users = [u for u in source.get("user_ids", []) if u in remaining]
        if users:
            sources.append({**source, "user_ids": users})
    if not sources:
        raise StaleSnapshot("dec.status continuing objection lost its evidence")
    primary = sources[0]
    primary["type"] = "primary"
    key = stable_entry_id("decision", f"continuing:{space}:{vote['id']}")
    data = {
        "sources": sources,
        "supersedes": [vote["id"]],
        "episode_id": primary.get("episode_id"),
        "conversation_id": primary.get("conversation_id"),
        "user_labels": {u: s.get("author_name") or u for s in sources for u in s["user_ids"]},
        **({"subject": extra["subject"]} if extra.get("subject") else {}),
    }
    cur.execute(
        sql.CONTINUE_OBJECTION,
        (
            key,
            primary.get("chat_time") or vote["chat_time"],
            remaining,
            json_value(data),
            space,
            vote["id"],
        ),
    )
    if cur.rowcount != 1:
        raise StaleSnapshot("dec.status lost shared objection")


def _last_position(position: dict, user: str) -> float:
    """A late switch cannot undo the same member's later confirmation."""
    latest = decision_time(position)
    for source in position.get("extra", {}).get("sources", ()):
        if user in source.get("user_ids", ()) and source.get("type") == "confirmation":
            latest = max(latest, time_key(source.get("chat_time")))
    return latest


def unifying_join(row: dict, target: str, known: dict, witness: str | None) -> str | None:
    """Return the parent only when the sole remaining opponent switches sides."""
    position = known.get(target, {})
    parent = position.get("parent_decision_id") or target
    root = known.get(parent, {})
    users = row.get("user_ids", [])
    if (
        root.get("status") != EntryStatus.ACTIVE
        or position.get("status") not in (EntryStatus.ACTIVE, EntryStatus.CONFLICT)
        or len(users) != 1
        or users[0] in position["user_ids"]
        or (witness is not None and witness != position["content"])
    ):
        return None
    votes = [
        v
        for v in known.values()
        if v.get("status") == EntryStatus.CONFLICT and v.get("parent_decision_id") == parent
    ]
    if len(votes) != 1:
        return None
    source = votes[0] if target == parent else root
    if source["user_ids"] != users or time_key(row["chat_time"]) <= max(
        decision_time(root), decision_time(votes[0]), _last_position(source, users[0])
    ):
        return None
    return parent


def _promote_vote(cur: Any, space: str, root: dict, vote: str, when: str) -> None:
    """Keep the supported position's ID, wording and evidence when consensus flips."""
    from .add_merge import StaleSnapshot

    metadata = {
        "supersedes": [root["id"]],
        "effective_time": when,
        "status_updated_by": None,
        "status_reason": "All members now support this position.",
    }
    cur.execute(
        sql.UPDATE_DECISION_STATUS, (EntryStatus.ACTIVE, None, json_value(metadata), space, vote)
    )
    if cur.rowcount != 1:
        raise StaleSnapshot("dec.status lost winning objection")
    if topics := root["topic_ids"]:
        cur.execute(sql.BIND_DECISION_TOPICS, (space, vote, topics, topics))


def defer_new_objection_joins(part: dict, batch: dict) -> dict | None:
    """Insert a new objection before evaluating switches to it in the same transaction."""
    joins = {
        key: target
        for key, target in part["joins"].items()
        if target in part["rows"]
        and part["updates"].get(target, {}).get("status") == EntryStatus.CONFLICT
        and key not in part["joined_replays"]
    }
    if not joins:
        return None
    snapshot = dict(part["snapshot"])
    for target in set(joins.values()):
        snapshot[target] = (EntryStatus.CONFLICT, part["updates"][target]["target_id"], 1)
    for key in joins:
        del part["joins"][key]
    return {
        "rows": {key: part["rows"].pop(key) for key in joins},
        "joins": joins,
        "updates": {},
        "snapshot": snapshot,
        "basis": {target: part["rows"][target] for target in joins.values()},
        "confirmations": batch.get("confirmations", {}),
        "join_results": batch["join_results"],
    }


def apply_existing_joins(
    cur: Any, space: str, batch: dict, ids: dict, scoped: dict
) -> tuple[dict, set]:
    """Independent confirmations never join the dependency graph of a queued edit."""
    from .add_merge import StaleSnapshot
    from .decision_status import _read, _snapshot, apply_status
    from .decision_targets import follow_target, lineage

    existing = {k: t for k, t in batch.get("joins", {}).items() if t in batch["snapshot"]}
    if not existing:
        return batch, set()
    affected = set()
    parents = set(existing.values())
    # A conflict points to the rule it disputes, never to an equivalent successor.
    votes = {
        item: batch["snapshot"][item][1]
        for item in parents
        if batch["snapshot"][item][0] == EntryStatus.CONFLICT
    }
    chain = lineage(cur, space, list(parents))
    resolved = {}
    for key, source in existing.items():
        row = batch["rows"][key]
        operation = batch.get("confirmations", {}).get(key, {})
        target = (
            source
            if source in votes or operation.get("target_mode") == "fixed"
            else follow_target(chain, source, row)
        )
        resolved[key] = target
    candidates = set(resolved.values()) | parents | set(votes.values())
    if votes:
        # Another vote may have arrived or split since judgment. Count every
        # live alternative before deciding whether the last opponent left.
        roots = sorted(set(votes.values()))
        cur.execute(sql.DECISION_FAMILIES, (space, roots, roots))
        candidates.update(r["id"] for r in cur.fetchall())
    families = parents | set(votes.values())
    # These objections already belong to the publication dependency set.
    # Never withdraw an objection first seen after judgment.
    objections = defaultdict(list)
    for item, (status, parent, _) in batch["snapshot"].items():
        if (
            status == EntryStatus.CONFLICT
            and parent in families
            and item not in batch["updates"]
            and parent not in batch["updates"]
        ):
            objections[parent].append(item)
            candidates.add(item)
    prior = _read(cur, space, sorted(candidates), lock=True, selected=[], with_sources=bool(votes))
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
            if not old or not confirmed(old["content"], witness):
                continue
            if candidate in votes:
                parent = votes[candidate]
                if old["status"] != EntryStatus.ARCHIVED and not (
                    old["status"] == EntryStatus.CONFLICT
                    and old["parent_decision_id"] == parent
                    and current.get(parent, {}).get("status") == EntryStatus.ACTIVE
                ):
                    raise StaleSnapshot("dec.status objection lost its active parent")
            elif old["status"] not in (EntryStatus.ACTIVE, EntryStatus.ARCHIVED):
                continue
            row["extra"]["confirmed_content"] = witness
            joins[key] = candidate
            receipts[row["draft_id"]] = [candidate]
            break
        else:
            raise StaleSnapshot("dec.status lost join target")
    for key, target in sorted(
        joins.items(), key=lambda pair: decision_time(batch["rows"][pair[0]])
    ):
        row, position = batch["rows"][key], current[target]
        if (
            target != existing[key]
            or position["status"] not in (EntryStatus.ACTIVE, EntryStatus.CONFLICT)
            or row["extra"]["confirmed_content"] != position["content"]
            or len(row["user_ids"]) != 1
            or row["user_ids"][0] in position["user_ids"]
        ):
            continue
        user = row["user_ids"][0]
        parent = position["parent_decision_id"] or target
        if parent in batch["updates"] or target in batch["updates"]:
            continue
        if (
            target != parent
            and parent not in joins.values()
            and not any(c.get("target_id") == parent for c in batch["updates"].values())
        ):
            root = current[parent]
            if unifying_join(row, target, current, row["extra"]["confirmed_content"]):
                updates[parent] = {
                    "status": EntryStatus.ARCHIVED,
                    "target_id": target,
                    "reason": "The last opponent adopted the other position.",
                    "promote_at": row["chat_time"],
                }
            elif (
                user in root["user_ids"]
                and len(root["user_ids"]) > 1
                and _last_position(root, user) < decision_time(row)
            ):
                # Keep the rule and its original sources intact. Only the set
                # of current supporters changes when one coauthor switches.
                root["user_ids"] = [u for u in root["user_ids"] if u != user]
                cur.execute(
                    sql.APPEND_DECISION_CONFIRMATIONS,
                    (root["user_ids"], root["topic_ids"], json_value({}), space, parent),
                )
                if cur.rowcount != 1:
                    raise StaleSnapshot("dec.status lost shared decision")
                affected.update(root["topic_ids"])
        # A switch to either the parent or another objection retires only
        # this member's earlier position. Its history stays under the parent.
        for item in objections[parent]:
            if item == target:
                continue
            vote = current.get(item)
            if (
                vote
                and vote["status"] == EntryStatus.CONFLICT
                and vote["parent_decision_id"] == parent
                and user in vote["user_ids"]
                and _last_position(vote, user) < decision_time(row)
            ):
                change = updates.setdefault(
                    item,
                    {
                        "status": EntryStatus.ARCHIVED,
                        "target_id": parent,
                        "reason": "A member switched to another position.",
                        "leaving": [],
                    },
                )
                change["leaving"].extend(row["user_ids"])
    part = {
        "rows": {k: batch["rows"][k] for k in existing},
        "snapshot": _snapshot(prior),
        "joins": joins,
        "updates": updates,
    }
    for parent, change in updates.items():
        if when := change.get("promote_at"):
            _promote_vote(cur, space, current[parent], change["target_id"], when)
    affected.update(apply_status(cur, space, part, ids, scoped, validated=prior))
    return {
        **batch,
        "rows": {k: r for k, r in batch["rows"].items() if k not in existing},
        "joins": {k: v for k, v in batch["joins"].items() if k not in existing},
    }, affected
