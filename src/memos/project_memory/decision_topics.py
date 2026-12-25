"""Split a shared rule only in the Topics covered by the amendment."""

from __future__ import annotations

from typing import Any

from memos.project_dbs.postgres_writer import stable_entry_id

from .add_store import json_value
from .judge import ModelError


def validate_scope(action: dict, key: str, parents: list[str], known: dict) -> None:
    scopes = [{t["id"] for t in known[parent].get("topics", ())} for parent in parents]
    incoming = {t["id"] for t in known[key].get("topics", ())}
    candidates = set().union(*scopes)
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
    elif any(len(scope) > 1 for scope in scopes):
        if not incoming.intersection(candidates):
            raise ModelError("dec.status choose target_topic_ids for a shared predecessor")
        action["target_topic_ids"] = sorted(incoming & candidates)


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
        if selected and not destination["topic_ids"]:
            destination["topic_ids"] = selected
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
        """INSERT INTO project_entries
           (id,space_id,topic_ids,entry_type,status,parent_decision_id,content,
            chat_time,user_ids,extra,embedding)
           SELECT %s,space_id,%s,'decision',1,%s,content,chat_time,user_ids,
                  (extra - 'joined_drafts' - 'topic_successors') || %s::jsonb,embedding
           FROM project_entries WHERE space_id=%s AND id=%s AND status=0 AND entry_type='decision'""",
        (split["history"], split["topics"], target, json_value(metadata), space, source),
    )
    cur.execute(
        """UPDATE project_entries SET topic_ids=%s, version=version+1,
           update_time=clock_timestamp(), extra=jsonb_set(extra,'{topic_successors}',
             COALESCE(extra->'topic_successors','{}'::jsonb) || %s::jsonb)
           WHERE space_id=%s AND id=%s AND entry_type='decision' AND status=0""",
        (split["remaining"], json_value(dict.fromkeys(split["topics"], target)), space, source),
    )
