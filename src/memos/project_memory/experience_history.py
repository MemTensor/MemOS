"""Explicitly addressed Experience revisions branch from their own evidence."""

from __future__ import annotations

import re

from dataclasses import replace

from memos.project_memory._input_language import INPUT_PATTERNS

from . import experience
from .add_entry_fields import experience_version
from .decision_targets import at_or_after
from .types import CARD_FIELDS, EXP_ADD, EXP_CONFIRM, EXP_REFUTE, EXP_UPDATE, ExperienceCard


def _revisions(card: ExperienceCard):
    for ordinal, record in enumerate(card.history):
        yield record.get("revision_id") or f"{card.id}@{ordinal}", record


def _content_source(card: ExperienceCard) -> dict:
    """Confirmations can advance the evidence time without replacing the method."""
    newest = {}
    for source in card.sources:
        if (
            source.get("action") in (EXP_ADD, EXP_UPDATE, EXP_REFUTE)
            and not source.get("opposed_by")
            and source.get("chat_time")
            and at_or_after(source, newest)
        ):
            newest = source
    if newest:
        return newest
    # Legacy cards can have a timestamp but no original source. Prefer the
    # snapshot taken before the first confirmation of this content version.
    for row in card.history:
        if not row.get("parent_revision_id") and row.get("version") == card.version:
            return {"chat_time": row.get("time") or card.time}
    return {"chat_time": card.time}


def as_of(
    card: ExperienceCard, message: dict, pinned: str | None
) -> tuple[ExperienceCard | None, str | None]:
    """Resolve a live target at message time, without inventing a predecessor."""
    if at_or_after(message, _content_source(card)):
        return card, pinned
    if pinned:
        return None, pinned
    # A branch amends only its own revision. It is never the live predecessor.
    for key, row in reversed(list(_revisions(card))):
        if row.get("parent_revision_id") or not row.get("time") or not row.get("card"):
            continue
        count = row.get("source_count") or 0
        source = card.sources[count - 1] if 0 < count <= len(card.sources) else {}
        if at_or_after(message, {**source, "chat_time": row["time"]}):
            return select(card, key), key
    return None, None


def _confirmed_head(records: dict[str, dict], key: str) -> str:
    """A confirmation extends the same evidence chain. An edit has its own content."""
    for child, row in records.items():
        if (
            row.get("parent_revision_id") == key
            and (row.get("source") or {}).get("action") == EXP_CONFIRM
        ):
            key = child
    return key


# Product versions mentioned as background are not references to a saved card.
_CARD = INPUT_PATTERNS["card_reference"]
_PREVIOUS = re.compile(
    INPUT_PATTERNS["previous_card"]
    + _CARD
    + r"|\bprevious (?:version|revision)\b(?! of (?!the (?:method|card)))",
    re.I,
)
_ARCHIVED = re.compile(
    INPUT_PATTERNS["archived_card"]
    + _CARD
    + r"|\b(?:old|earlier|historical) (?:version|revision|method)\b(?! of )",
    re.I,
)


def addressed(
    card: ExperienceCard, source: str, pinned: str | None
) -> tuple[ExperienceCard | None, str | None]:
    """Resolve the source locally. Only one version may enter the model's candidate list."""
    if pinned:
        return select(card, pinned), pinned
    if card.id in source:
        keys = set(
            re.findall(
                rf"(?<![\w-]){re.escape(card.id)}(?:@|#history-)\d+(?![a-zA-Z0-9_-])",
                source,
                flags=re.ASCII,
            )
        )
        if len(keys) > 1:
            return None, None
        if keys:
            key = keys.pop()
            return select(card, key), key
    if _PREVIOUS.search(source):
        # A confirmation is a new snapshot, but it does not change the method.
        previous = next(
            (
                k
                for k, r in reversed(list(_revisions(card)))
                if not r.get("parent_revision_id") and r.get("version") != card.version
            ),
            None,
        )
        return (select(card, previous), previous) if previous else (None, None)
    if not _ARCHIVED.search(source):
        return card, None

    # A date or an exact reference to a former method must identify a single
    # revision. Do not let a general mention of an older version retarget a write.
    records = dict(_revisions(card))
    matches = set()
    for key, record in records.items():
        date = str(record.get("time") or "")[:10]
        steps = (record.get("card") or {}).get("apply_steps")
        if (len(date) == 10 and date in source) or (steps and steps in source):
            matches.add(_confirmed_head(records, key))
    if len(matches) != 1:
        return None, None
    key = matches.pop()
    return select(card, key), key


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
