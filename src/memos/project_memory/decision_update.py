"""Bind complete Decision replacements to verified member evidence."""

from __future__ import annotations

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.item import EntryStatus

from .add_evidence import unwitnessed_tokens
from .add_limits import LIMITS, count_units
from .judge import ModelError
from .types import time_key


def validate_updates(
    changes: dict,
    known: dict,
    pending: set,
    splits: dict,
    matches: dict,
    full: set[str] | None = None,
) -> None:
    """Only an active successor can use evidence from its archived predecessors."""
    split_targets = {key for targets in splits.values() for key in targets}
    parents = {}
    for source, change in changes.items():
        if change["status"] == EntryStatus.ARCHIVED and (
            source in pending
            or known[source]["status"] == EntryStatus.ACTIVE
            or (
                known[source]["status"] == EntryStatus.ARCHIVED
                and changes.get(change["target_id"], {}).get("historical_ref")
            )
        ):
            parents.setdefault(change["target_id"], {})[source] = known[source]
    for key, item in changes.items():
        prior = parents.get(key, {})
        if item.get("write_type") == "overwrite":
            if any(
                match["id"] in prior and match.get("relation") == "possible_partial_replace"
                for match in matches.get(key, [])
            ):
                raise ModelError(
                    f"dec.status partial change for {key} needs an evidenced modify "
                    "or verified retained terms, never a standalone overwrite"
                )
            if key in split_targets:
                raise ModelError("dec.status overwrite cannot split an existing decision")
            continue
        if "updated_content" not in item and "inherit_from" not in item:
            if key not in split_targets and any(
                match["id"] in prior
                and match.get("relation") in {"possible_update", "possible_partial_replace"}
                for match in matches.get(key, [])
            ):
                raise ModelError(f"dec.status include updated_content and inherit_from for {key}")
            continue
        text = item.get("updated_content")
        if not prior:
            raise ModelError(
                f"dec.status updated_content requires a complete active replacement for {key}. "
                f"No eligible predecessor has action archived with target_id {key}. "
                "For a compatible addition, omit both updated_content and inherit_from. "
                "Only archive an earlier decision if the new rule actually replaces it."
            )
        if (
            key not in pending
            or item["status"] != EntryStatus.ACTIVE
            or key in split_targets
            or not isinstance(text, str)
            or not text.strip()
            or "\x00" in text
            or "[scope:" in text.lower()
            or count_units(text) > LIMITS.decision
        ):
            raise ModelError("dec.status updated_content requires a complete active replacement")
        if full and key in full:
            # The model supplied a whole body. Never attach rejected source spans.
            item["updated_content"] = text.strip()
            continue
        refs = item.get("inherit_from")
        if (
            not isinstance(refs, list)
            or not all(isinstance(ref, str) for ref in refs)
            or len(set(refs)) != len(refs)
        ):
            raise ModelError("dec.status inherit_from must list unique source IDs")
        evidence = {}
        for label, row in prior.items():
            if label in pending and time_key(row["chat_time"]) >= time_key(known[key]["chat_time"]):
                continue
            if not row.get("quote"):
                continue
            evidence[label] = (label, 0)
            for i, _ in enumerate(row.get("supporting_sources", []), 1):
                evidence[f"{label}.s{i}"] = (label, i)
        if any(ref not in evidence for ref in refs):
            raise ModelError(
                "dec.status inherit_from requires evidence from an earlier replaced decision"
            )
        witness = "\n".join(
            v
            for row in [*prior.values(), known[key]]
            for v in (row["content"], row.get("quote"))
            if v
        )
        if unwitnessed_tokens(text, witness, check_numbers=False):
            raise ModelError("dec.status updated_content contains unsupported identifiers")
        item["updated_content"] = text.strip()
        # A supporting span can describe a superseded restriction. Keep the
        # primary amendment it qualifies so the old quote cannot stand alone.
        selected = {}
        for ref in refs:
            parent, index = evidence[ref]
            selected[parent, 0] = None
            selected[parent, index] = None
        item["inherit_from"] = list(selected)


def attach_sources(cur: Any, space: str, pending: dict, changes: dict, active: set) -> None:
    """Resolve evidence under the commit lock. Never copy an old vote as a new confirmation."""
    from .add_merge import StaleSnapshot

    required = {parent for item in changes.values() for parent, _ in item.get("inherit_from", [])}
    if not required:
        return
    parents = {key: pending[key] for key in required if key in pending}
    stored = required - parents.keys()
    if stored:
        if stored - active:
            raise StaleSnapshot("dec.status inherited source is no longer active")
        cur.execute(sql.RETAINED_DECISION_PARENTS, (space, sorted(stored)))
        parents.update({row["id"]: row for row in cur.fetchall()})
    for key, item in changes.items():
        if not item.get("inherit_from"):
            continue
        row = pending[key]
        sources = list(row["extra"]["sources"])
        for parent, index in item["inherit_from"]:
            before = changes.get(parent, {})
            if (
                parent not in parents
                or before.get("status") != EntryStatus.ARCHIVED
                or before.get("target_id") != key
            ):
                raise StaleSnapshot("dec.status inherited source lost its replacement edge")
            original = parents[parent]["extra"].get("sources") or []
            eligible = original[:1] + [s for s in original[1:] if s.get("type") == "supporting"]
            if type(index) is not int or not 0 <= index < len(eligible):
                raise StaleSnapshot("dec.status missing inherited source")
            source = eligible[index]
            _append_support(sources, source)
        # Leave the staged draft intact for replay and validation.
        row["extra"] = {**row["extra"], "sources": sources}


def _append_support(sources: list[dict], source: dict) -> None:
    """Prefer a verified longer quote within one message. Never replace the primary."""

    def identity(s: dict) -> tuple:
        return (s.get("conversation_id") or s.get("episode_id"), s["message_id"])

    covered = []
    for i, other in enumerate(sources):
        if identity(source) != identity(other):
            continue
        if source["quote"] in other["quote"]:
            return
        if i and other["quote"] in source["quote"]:
            covered.append(i)
    for index in reversed(covered):
        sources.pop(index)
    sources.append({**source, "type": "supporting"})
