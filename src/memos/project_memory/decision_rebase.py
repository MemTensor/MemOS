"""Validate precisely the portion edited by a previously checked Decision plan."""

from __future__ import annotations

import re

from typing import Any

from memos.log import get_logger

from .add_limits import LIMITS, count_units
from .decision_evidence import decision_subject
from .decision_targets import resolve_target


logger = get_logger(__name__)
# Keep delimiters so validation cannot change the current wording around the edit.
_BOUNDARY = re.compile(r"([。；;！？!?\n]|(?<!\d)\.(?=\s|$))")


def rebase_content(before: str, after: str, current: str) -> str | None:
    """Only replace unambiguous complete clauses. Never transplant a bare digit."""
    if current == before:
        return after
    original, revised, live = (_BOUNDARY.split(s) for s in (before, after, current))
    if len(original) != len(revised) or original[1::2] != revised[1::2]:
        return None
    replacements = {}
    for old, new in zip(original[::2], revised[::2], strict=True):
        if old == new:
            continue
        if (
            len(old.strip()) < 3
            or not new.strip()
            or old.strip().isnumeric()
            or sum(s.strip() == old.strip() for s in original) != 1
            or old not in live
            or sum(s.strip() == old.strip() for s in live) != 1
        ):
            return None
        replacements[old] = new
    if not replacements:
        return None
    merged = "".join(replacements.get(part, part) for part in live)
    return merged if count_units(merged) <= LIMITS.decision else None


def retry_sources(cur: Any, space: str, rows: dict) -> dict[str, str]:
    sources = {}
    for key, row in rows.items():
        edit = row.get("decision_edit")
        if not edit or edit.get("key") != key or edit.get("draft") != row["content"]:
            continue
        operation = {
            **row,
            "target_mode": edit["action"].get("target_mode", "latest"),
            "historical_ref": edit["action"].get("historical_ref", False),
            "topic_ids": edit["action"].get("target_topic_ids") or row.get("topic_ids", []),
        }
        sources[key] = resolve_target(cur, space, edit["source"], operation)
    return sources


def recover_edits(rows: dict, prior: list[dict], sources: dict, snapshot: dict) -> dict:
    """Rebuild a replacement edge and its evidence on the fresh read, before indexing."""
    existing = {r["id"]: r for r in prior}
    updates = {}
    for key, source in sources.items():
        if key in snapshot:
            continue
        row = rows[key]
        edit = row["decision_edit"]
        change = dict(edit["action"])
        before = edit.get("before")
        live = existing.get(source)
        refs = change.get("inherit_from", [])
        text = None
        if (
            live
            and before
            and source not in updates
            and live["status"] in (0, 1)
            and decision_subject(live) == before["subject"]
            and all(index == 0 for _, index in refs)
            and not any(r["status"] == 2 and r["parent_decision_id"] == source for r in prior)
        ):
            text = rebase_content(before["content"], edit["after"], live["content"])
        if text is None:
            row["retry_target"] = source
            logger.info(
                "s4_modify_model_retry entry_type=decision draft_id=%s target=%s",
                row["draft_id"],
                source,
            )
            continue
        logger.info(
            "s4_modify_reuse entry_type=decision draft_id=%s target=%s", row["draft_id"], source
        )
        if "updated_content" in change or text != row["content"]:
            change.update(updated_content=text, inherit_from=[[source, 0]] if refs else [])
            row["extra"]["draft_content"] = row["content"]
            row["content"] = text
            row.pop("embedding", None)
        row["extra"]["supersedes"] = [source]
        updates[key] = change
        updates[source] = {"status": 1, "target_id": key, "reason": change["reason"]}
    return updates
