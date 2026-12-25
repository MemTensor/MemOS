"""Resolve explicitly cited Decision versions without listing revision history."""

from __future__ import annotations

import json
import re

from calendar import month_abbr, month_name
from typing import Any

from memos.project_dbs import sql


# The original message is the only source for opening an archived target.
# A generated summary or a recalled Topic mentioning an old rule cannot do so.
_PAST = re.compile(
    r"\b(?:old|archived|earlier|previous|historical|prior|superseded)\b"
    r"|旧版|老版|旧(?:的)?(?:决策|规则|方案|规定)|原先的|历史版本|已归档|上一版|之前的|早先的",
    re.IGNORECASE,
)
_RULE_BEFORE = re.compile(
    r"\b(?:rule|decision|revision|version|policy) (?:of|from|dated)\s*$", re.I
)
_RULE_AFTER = re.compile(
    r"\s*(?:(?:rule|decision|revision|version|policy)\b|的?\s*(?:决策|规则|那条|版本|方案|规定))",
    re.I,
)
_DATE = re.compile(r"(?<!\d)(?:(\d{4})[-年/]|(?=\d{1,2}月))(\d{1,2})[-月/](\d{1,2})(?!\d)日?")
_MONTHS = {names[i].lower(): i for names in (month_name, month_abbr) for i in range(1, 13)}
_MONTH_DAY = re.compile(r"\b([a-z]+)\.?\s+(\d{1,2})(?:st|nd|rd|th)?\b(?:,?\s+(\d{4})\b)?", re.I)


def _reference(source: str) -> dict | None:
    ids = re.findall(r"decision_[a-f0-9]{32}", source)
    past = _PAST.search(source)
    days = []
    for pattern in (_DATE, _MONTH_DAY):
        for match in pattern.finditer(source):
            if pattern is _DATE:
                year, month, day = match.groups()
            else:
                name, day, year = match.groups()
                if not (month := _MONTHS.get(name.lower())):
                    continue
            if (
                past
                or _RULE_BEFORE.search(source[: match.start()])
                or _RULE_AFTER.match(source, match.end())
            ):
                days.append(f"{year + '-' if year else ''}{int(month):02}-{int(day):02}")
    if not (ids or past or days):
        return None
    label = re.split(r"[:：]", source, maxsplit=1)
    return {
        "source": source,
        "ids": ids,
        "days": days,
        "label": label[0].strip() if len(label) > 1 else None,
        "previous": bool(re.search(r"previous (?:version|revision)|上一版", source, re.IGNORECASE)),
    }


def referenced_history(
    cur: Any, space: str, prior: list[dict], incoming: dict, candidates: dict | None = None
) -> list[dict]:
    """Look up only cited revisions, within each input's own candidate chains."""
    active = {r["id"] for r in prior if r["status"] == 0}
    if not active:
        return []
    refs = []
    for key, row in incoming.items():
        if row.get("decision_edit"):
            continue  # Pinned retries already look up their exact target.
        ref = _reference(row.get("source_message") or row.get("quote") or "")
        if not ref:
            continue
        roots = active if candidates is None else active.intersection(candidates.get(key, ()))
        if roots:
            refs.append(dict(ref, draft=key, roots=sorted(roots)))
    if not refs:
        return []
    cur.execute(sql.REFERENCED_DECISION_HISTORY, (json.dumps(refs), space))
    matches = {}
    for row in cur.fetchall():
        # Only two rows per source are needed to distinguish a unique reference
        # from an ambiguous one. Never break a tie by recency.
        matches.setdefault(row.pop("draft"), []).append(row)
    selected = {}
    for draft, hits in matches.items():
        if len(hits) > 1 and hits[0]["strength"] == hits[1]["strength"]:
            continue
        target = hits[0]
        selected.setdefault(target["id"], target).setdefault("referenced_by", []).append(draft)
    return list(selected.values())


def history_aliases(old: list[dict], history: list[dict], labels: dict) -> None:
    by_id = {r["id"]: r for r in old}
    for row in history:
        parent = row["parent_decision_id"]
        if parent not in by_id or row["id"] in labels:
            continue
        owners = [labels[k] for k in row["referenced_by"] if k in labels]
        if not owners:
            continue
        entries = by_id[parent].setdefault("history", [])
        label = f"{labels[parent]}.h{len(entries) + 1}"
        labels[row["id"]] = label
        entries.append(
            {
                "id": label,
                "referenced_by": owners,
                "status": 1,
                "parent_decision_id": labels[parent],
                "content": row["content"],
                "chat_time": str(row["chat_time"]),
                "subject": row.get("subject"),
                "quote": row.get("quote"),
            }
        )


def visible_history(old: list[dict], pending: set[str]) -> list[dict]:
    """A segmented model call must not see the references of a different window."""
    visible = []
    for root in old:
        if root.get("history"):
            root = dict(root)
            aliases = [
                r
                for r in root.pop("history")
                if not pending.isdisjoint(r.get("referenced_by", pending))
            ]
            if aliases:
                root["history"] = aliases
        visible.append(root)
    return visible


def known_rows(old: list[dict], new: list[dict]) -> dict:
    known = {r["id"]: r for r in old + new}
    for root in old:
        for r in root.get("history", ()):
            known[r["id"]] = r
    return known


def require_specific_history(target: dict, incoming: dict, known: dict) -> None:
    """A repeated statement alone cannot identify which historical occurrence was cited."""
    from .judge import ModelError

    if "referenced_by" in target:
        if incoming["id"] not in target["referenced_by"]:
            raise ModelError("dec.status only the citing draft may address this archived decision")
        return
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
