"""Explicitly addressed Experience revisions branch from their own evidence."""

from __future__ import annotations

from dataclasses import replace

from . import experience
from .add_entry_fields import experience_version
from .topic_context import _number
from .types import CARD_FIELDS, EXP_CONFIRM, ExperienceCard


def _revisions(card: ExperienceCard):
    for ordinal, record in enumerate(card.history):
        yield record.get("revision_id") or f"{card.id}@{ordinal}", record


def _confirmed_head(records: dict[str, dict], key: str) -> str:
    """A confirmation extends the same evidence chain. An edit has its own content."""
    for child, row in records.items():
        if (
            row.get("parent_revision_id") == key
            and (row.get("source") or {}).get("action") == EXP_CONFIRM
        ):
            key = child
    return key


def candidates(card: ExperienceCard) -> dict:
    """Avoid sending citations, sources, or an unbounded chain of confirmations to the LLM."""
    limit = _number("EXPERIENCE_HISTORY_LIMIT", 5, 0)
    width = _number("EXPERIENCE_HISTORY_CHARS", 200)
    recent = []
    seen = set()
    records = dict(_revisions(card))
    superseded = {
        row.get("parent_revision_id")
        for row in records.values()
        if (row.get("source") or {}).get("action") == EXP_CONFIRM
    }
    for key, row in reversed(records.items()):
        if len(recent) >= limit:
            break
        if key in superseded:
            continue
        fields = row.get("card") or {}
        signature = (row.get("version"), row.get("parent_revision_id"))
        if not fields or signature in seen:
            continue
        seen.add(signature)
        recent.append(
            {
                "revision_id": key,
                "time": row.get("time"),
                "version": row.get("version"),
                **{
                    k: v[:width]
                    for k, v in fields.items()
                    if k in CARD_FIELDS and isinstance(v, str) and v
                },
            }
        )
    return {"revision_id": experience.revision_id(card), "history": recent}


def select(card: ExperienceCard, key: str | None) -> ExperienceCard | None:
    """The default is the live card. A pinned edit never falls back to its successor."""
    if key is None or key == experience.revision_id(card):
        return card
    records = dict(_revisions(card))
    row = records.get(_confirmed_head(records, key))
    if not row or not row.get("card"):
        return None
    sources = []
    base = row
    while parent := base.get("parent_revision_id"):
        if parent not in records or len(sources) >= len(records):
            return None
        sources.append(base["source"])
        base = records[parent]
    count = base.get("source_count") or 0
    return replace(
        card,
        **{f: row["card"].get(f) for f in CARD_FIELDS if f in row["card"]},
        history=[],
        sources=[*card.sources[:count], *reversed(sources)],
        time=row.get("time") or "",
        version=int(row.get("version") or 1),
        author_ids=list(row.get("user_ids") or []),
        exp_status=row.get("exp_status") or "candidate",
        signal=row.get("signal") or "none",
        confidence=float(row.get("confidence", 0.5)),
        last_supported_at=row.get("last_supported_at") or "",
    )


def append(current: ExperienceCard, previous: str, updated: ExperienceCard) -> None:
    """Retain the original snapshot. A new branch event owns exactly one additional source."""
    current.history.append(
        experience_version(
            {
                "parent_revision_id": _confirmed_head(dict(_revisions(current)), previous),
                "revision_id": f"{current.id}#history-{len(current.history)}",
                "version": updated.version,
                "time": updated.time,
                "card": updated.card(),
                "user_ids": updated.author_ids,
                "exp_status": updated.exp_status,
                "signal": updated.signal,
                "confidence": updated.confidence,
                "last_supported_at": updated.last_supported_at,
                "source": updated.sources[-1],
            }
        )
    )
