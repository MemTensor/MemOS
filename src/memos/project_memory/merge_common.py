"""Helpers shared by the per-kind merge modules: one statement's source, and Topic lists."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

from memos.project_dbs.evidence import source_records, source_user_ids
from memos.project_dbs.postgres_writer import merge_anchors

from .add_evidence import anchor_keys
from .judge import NO, ModelError
from .types import as_list, time_key


if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from .types import DecisionDraft


def rejected_keys(judge: Callable, scope: str, state: dict, questions: dict) -> set[str]:
    """Only an explicit no excludes a merge candidate or blocks a proposal."""
    try:
        answers = judge(scope, state, questions) or {}
    except ModelError:
        return set()
    return {key for key in questions if getattr(answers.get(key), "value", None) == NO}


def _iso_utc(value: Any) -> str:
    timestamp = time_key(value)
    return (
        datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        if timestamp != float("-inf")
        else ""
    )


def normalized_text(value: Any) -> str:
    """Text with its whitespace removed, for comparing two statements of one value."""
    return "".join(str(value or "").split())


def _submitters(draft: dict, message_id: str) -> list[str]:
    """Submission identities belong to the quoted message, independently of its speaker."""
    ids = []
    for source in source_records(draft):
        messages = source.get("message_ids") or []
        if not messages or message_id in messages:
            ids.extend(source_user_ids(source))
    return list(dict.fromkeys(ids))


def _timeline_sources(draft: dict, episode: dict) -> list[dict]:
    return [
        {
            "conversation_id": episode.get("conversation_id"),
            "episode_id": episode["id"],
            "message_id": message_id,
            "user_ids": _submitters(draft, message_id),
        }
        for message_id in dict.fromkeys(ref["message_id"] for ref in draft["source_refs"])
    ]


def draft_source(draft: DecisionDraft, episode: dict) -> dict:
    """The statement behind a decision change, as a decision source."""
    return {
        "conversation_id": episode.get("conversation_id") or "",
        "message_id": draft.message_id,
        "quote": draft.quote,
        "user_ids": list(draft.submitter_ids),
        "episode_id": episode["id"],
    }


def cited_anchors(citations: Any, *topics: dict) -> Iterator[dict]:
    """Resolve cited observations to their original anchors.

    Citations are observation ids, which only resolve inside the Episode that observed them;
    the keys are what an entry of another Episode can intersect during cross-Topic recall.
    `topics` are the snapshots whose anchors may hold those observations (the entry's own
    Topic and, for a recalled entry, the Topic it lives in)."""
    wanted = {str(item) for item in citations or [] if item}
    if not wanted:
        return
    for topic in topics:
        for anchor in topic.get("anchors") or []:
            if not isinstance(anchor, dict):
                continue
            ids = {
                str(item)
                for item in (anchor.get("observation_id"), *(anchor.get("observation_ids") or []))
                if item
            }
            if ids & wanted:
                yield anchor


def citation_keys(citations: Any, *topics: dict) -> list[str]:
    """Search keys are independent of the limit on displayed code locations."""
    keys: set[str] = set()
    for anchor in cited_anchors(citations, *topics):
        key = anchor.get("key") or next(iter(anchor_keys([anchor])), None)
        if key:
            keys.add(str(key))
    return sorted(keys)


def _with_source(sources: list[dict], source: dict) -> list[dict]:
    """`sources` plus `source` unless the same statement (message and quote) is already there."""
    same = any(
        row.get("message_id") == source["message_id"] and row.get("quote") == source["quote"]
        for row in sources
    )
    return list(sources) if same else [*sources, source]


def _identity(row: dict, field: str) -> Any:
    if field == "sources":
        if row.get("conversation_id"):
            return row["conversation_id"]
        return (
            tuple(sorted(source_user_ids(row))),
            tuple(sorted(as_list(row.get("agent_id")))),
        )
    if field == "anchors":
        # Topic anchors are one per key (merge_anchors); a stored anchor without one gets the
        # first of its candidate keys, as the layout writes it.
        return row.get("key") or next(iter(anchor_keys([row])), None) or row.get("observation_id")
    return row.get("id")


def _extend(items: list[dict], additions: list[dict], field: str) -> list[dict]:
    if field == "sources":
        sources: dict[Any, dict] = {}
        for row in (*items, *additions):
            row = {**row, "user_ids": source_user_ids(row)}
            key = _identity(row, field)
            if key not in sources:
                sources[key] = row
                continue
            prior = sources[key]
            sources[key] = {
                **prior,
                **{
                    name: list(dict.fromkeys([*as_list(prior.get(name)), *as_list(row.get(name))]))
                    for name in ("user_ids", "agent_id")
                },
            }
        return list(sources.values())
    if field == "anchors":
        keyed = [{**row, "key": _identity(row, field)} for row in (*items, *additions)]
        return merge_anchors(keyed[: len(items)], keyed[len(items) :])
    out = {_identity(row, field): row for row in items}
    for row in additions:
        out.setdefault(_identity(row, field), row)
    return list(out.values())
