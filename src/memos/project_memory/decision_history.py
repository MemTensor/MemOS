"""Bounded read-only history aliases for explicit Decision references."""

from __future__ import annotations

from typing import Any

from memos.project_dbs import sql

from .topic_context import _number


def recent_history(cur: Any, space: str, prior: list[dict]) -> list[dict]:
    limit = _number("DECISION_HISTORY_LIMIT", 5, 0)
    roots = [r["id"] for r in prior if r["status"] == 0]
    if not roots or not limit:
        return []
    cur.execute(
        sql.RECENT_DECISION_HISTORY,
        (roots, space, limit),
    )
    return cur.fetchall()


def history_aliases(old: list[dict], history: list[dict], labels: dict) -> None:
    by_id = {r["id"]: r for r in old}
    for row in history:
        parent = row["parent_decision_id"]
        if parent not in by_id or row["id"] in labels:
            continue
        entries = by_id[parent].setdefault("history", [])
        label = f"{labels[parent]}.h{len(entries) + 1}"
        labels[row["id"]] = label
        entries.append(
            {
                "id": label,
                "status": 1,
                "parent_decision_id": labels[parent],
                "content": row["content"],
                "chat_time": str(row["chat_time"]),
                "subject": row.get("subject"),
                "quote": row.get("quote"),
            }
        )


def known_rows(old: list[dict], new: list[dict]) -> dict:
    known = {r["id"]: r for r in old + new}
    for root in old:
        for r in root.get("history", ()):
            known[r["id"]] = r
    return known


def require_specific_history(target: dict, incoming: dict, known: dict) -> None:
    """A repeated statement alone cannot identify which historical occurrence was cited."""
    from .judge import ModelError

    alternatives = [
        r
        for r in known.values()
        if r.get("status") == 1
        and r.get("parent_decision_id") == target.get("parent_decision_id")
        and r.get("content") == target.get("content")
        and r.get("subject") == target.get("subject")
    ]
    if len(alternatives) < 2:
        return
    source = incoming.get("source_message") or incoming.get("quote") or ""
    matches = [
        r["id"]
        for r in alternatives
        if str(r["chat_time"])[:10] in source or (r.get("quote") and r["quote"] in source)
    ]
    if matches != [target["id"]]:
        raise ModelError(
            "dec.status ambiguous historical revision. Reject unless the source uniquely identifies the intended revision."
        )
