"""Split a shared rule only in the Topics covered by the amendment."""

from __future__ import annotations

import re

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.postgres_writer import stable_entry_id

from .add_store import json_value
from .judge import ModelError


def _shared_instruction(action: dict, incoming: dict, parents: list[str], known: dict) -> bool:
    """Do not combine a change and a separate statement about an unaffected sibling."""
    source = incoming.get("source_message") or incoming.get("quote") or ""
    quote = action.get("topic_change_quote")
    if not isinstance(quote, str) or not quote.strip() or quote not in source:
        return False
    if re.search(r"(?:[。！？!?；;\n]|\.\s)\s*\S", quote):
        return False
    return all(
        title in quote
        for parent in parents
        for topic in known[parent].get("topics", ())
        if topic["id"] in action["target_topic_ids"]
        and (title := topic.get("title"))
        and title in source
    )


def _validate_split_text(action: dict, incoming: dict, parents: list[str], known: dict) -> None:
    """A separate sentence about an excluded Topic can contaminate later retrieval."""
    titles = {
        t["id"]: t["title"] for p in parents for t in known[p].get("topics", ()) if t.get("title")
    }
    chosen = set(action["target_topic_ids"])
    excluded = {titles[k] for k in titles.keys() - chosen}
    if not excluded:
        return
    selected = {titles[k] for k in titles.keys() & chosen}
    text = action.get("updated_content", incoming.get("content"))
    if not isinstance(text, str):
        return
    clauses = [c for c in re.split(r"[。！？!?；;\n]|\.\s+", text) if c.strip()]
    if len(clauses) > 1 and any(
        any(title in clause for title in excluded)
        and not any(title in clause for title in selected)
        and all(clause.strip() not in known[p]["content"] for p in parents)
        for clause in clauses
    ):
        raise ModelError(
            "dec.status write only the changed Topic. Remove separate sentences about "
            "excluded Topics from updated_content. Use modify if the original mixes Topics."
        )


def validate_scope(action: dict, key: str, parents: list[str], known: dict) -> None:
    scopes = [{t["id"] for t in known[parent].get("topics", ())} for parent in parents]
    incoming = {t["id"] for t in known[key].get("topics", ())}
    candidates = set().union(*scopes)
    if "topic_change_quote" in action and "target_topic_ids" not in action:
        raise ModelError("dec.status topic_change_quote requires target_topic_ids")
    if "target_topic_ids" in action:
        ids = action["target_topic_ids"]
        if (
            not isinstance(ids, list)
            or not ids
            or any(not isinstance(t, str) or t not in candidates for t in ids)
            or len(ids) != len(set(ids))
            or (incoming & candidates and set(ids) - incoming)
            or any(len(scope) > 1 and scope.isdisjoint(ids) for scope in scopes)
        ):
            raise ModelError("dec.status target_topic_ids must match the relevant candidate Topics")
        if (
            not incoming
            and any(len(scope.intersection(ids)) > 1 for scope in scopes)
            and not _shared_instruction(action, known[key], parents, known)
        ):
            raise ModelError(
                "dec.status narrow target_topic_ids to changed Topics only. Multiple shared "
                "Topics require one verbatim topic_change_quote changing them together."
            )
    elif any(len(scope) > 1 for scope in scopes):
        if not incoming.intersection(candidates):
            raise ModelError("dec.status choose target_topic_ids for a shared predecessor")
        action["target_topic_ids"] = sorted(incoming & candidates)
    for parent in action.get("resolved_parents", ()):
        topics = {t["id"] for t in known[parent].get("topics", ())}
        chosen = set(action.get("target_topic_ids") or incoming)
        if topics & chosen and topics - chosen:
            raise ModelError(
                "dec.status cannot resolve only some Topics. Use modify for a scoped edit."
            )
    if action.get("target_topic_ids") and any(len(scope) > 1 for scope in scopes):
        _validate_split_text(action, known[key], parents, known)


def plan_splits(prior: list[dict], pending: dict, changes: dict) -> dict:
    splits = {}
    for source in prior:
        key = source["id"]
        target = changes.get(key, {}).get("target_id")
        if source["status"] != 0 or target not in pending or changes[target]["status"] != 0:
            continue
        destination = pending[target]
        current = source.get("topic_ids") or []
        chosen = changes[target].get("target_topic_ids") or destination["topic_ids"]
        selected = [topic for topic in current if topic in chosen]
        if selected and changes[target].get("target_topic_ids"):
            destination["topic_ids"] = list(dict.fromkeys([*destination["topic_ids"], *selected]))
        if not selected or len(selected) == len(current):
            continue
        history = stable_entry_id("decision", f"scope:{key}:{target}")
        splits[key] = {
            "history": history,
            "topics": selected,
            "remaining": [t for t in current if t not in chosen],
            "successor": target,
            "kind": changes[target]["write_type"],
        }
        destination["extra"] = {
            **destination["extra"],
            "scoped_from": key,
            "supersedes": [history if k == key else k for k in destination["extra"]["supersedes"]],
        }
    return splits


def split_topics(cur: Any, space: str, source: str, split: dict) -> None:
    """Keep the live sibling and its version. Archive a copy under the changed scope only."""
    target = split["successor"]
    metadata = {
        "successor_id": target,
        "successor_kind": split["kind"],
        "status_updated_by": target,
        "scoped_from": source,
    }
    cur.execute(
        sql.SPLIT_DECISION_HISTORY,
        (split["history"], split["topics"], target, json_value(metadata), space, source),
    )
    cur.execute(
        sql.SPLIT_DECISION_MEMBERSHIP,
        (split["remaining"], json_value(dict.fromkeys(split["topics"], target)), space, source),
    )
