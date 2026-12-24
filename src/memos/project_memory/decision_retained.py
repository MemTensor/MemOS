"""Validate and persist the still-effective parts of a superseded Decision."""

from __future__ import annotations

import json
import re

from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.postgres_writer import stable_entry_id

from .add_evidence import unwitnessed_tokens
from .add_limits import LIMITS, count_units
from .decision_evidence import decision_subject, supporting_quotes
from .judge import ModelError
from .types import time_key


# Check explicit measurements independently of identifiers in newly excluded scopes.
_MEASURE = re.compile(
    r"(?<![\d.])(\d+(?:\.\d+)?)[ -]*(seconds?|minutes?|hours?|times?|ms|s|MB|GB|%|秒|分钟|小时|次)(?![A-Za-z])"
)
_UNITS = {
    "second": "s",
    "seconds": "s",
    "秒": "s",
    "minutes": "minute",
    "分钟": "minute",
    "hours": "hour",
    "小时": "hour",
    "次": "times",
    "time": "times",
}


def _measures(text: str) -> set[tuple[str, str]]:
    return {(value, _UNITS.get(unit, unit)) for value, unit in _MEASURE.findall(text)}


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def _witnesses(row: dict, quote: Any, *, allow_support: bool = False) -> bool:
    return _text(quote) and (
        quote in (row.get("quote") or row.get("child_quote") or "")
        or (allow_support and any(quote in source["quote"] for source in supporting_quotes(row)))
    )


def _check_quotes(quotes: Any, new: dict, replacements: list[str]) -> None:
    if not isinstance(quotes, list) or len(quotes) != len(replacements):
        raise ModelError("dec.status every partial change needs one quote")
    missing = set(replacements)
    for item in quotes:
        if (
            not isinstance(item, dict)
            or item.keys() != {"id", "quote"}
            or not _text(item["id"])
            or item["id"] not in missing
            or not _witnesses(new[item["id"]], item["quote"])
        ):
            raise ModelError("dec.status unverified change quote")
        missing.remove(item["id"])


def validate_partials(raw: Any, old: list[dict], new: list[dict], changes: dict) -> dict:
    """Return retained statements by local reference. No derived text becomes a quote."""
    if not isinstance(raw, list):
        raise ModelError("dec.status partial_replacements must be an array")
    if not raw:
        return {}
    prior = {r["id"]: r for r in old}
    pending = {r["id"]: r for r in new}
    seen = set()
    result = {}
    for group in raw:
        if not isinstance(group, dict) or group.keys() != {"old_id", "replaced_by", "retained"}:
            raise ModelError("dec.status invalid partial replacement")
        key, targets, retained = group["old_id"], group["replaced_by"], group["retained"]
        if (
            not _text(key)
            or key in seen
            or (key not in prior and key not in pending)
            or (key in prior and prior[key]["status"] != 0)
            or changes.get(key, {}).get("status") != 1
            or not isinstance(targets, list)
            or not targets
            or not all(_text(t) and t in pending for t in targets)
            or len(set(targets)) != len(targets)
            or changes[key].get("target_id") not in targets
            or not isinstance(retained, list)
            or not retained
        ):
            raise ModelError(
                "dec.status partial replacement needs one archived parent and new targets"
            )
        seen.add(key)
        source = prior[key] if key in prior else pending[key]
        subject = decision_subject(source)
        effective = time_key(source.get("effective_time") or source["chat_time"])
        contents = {source["content"].strip()}
        for target in targets:
            replaced_at = time_key(pending[target]["chat_time"])
            if (
                changes.get(target, {}).get("status") != 0
                or replaced_at < effective
                or (key in pending and replaced_at == effective)
            ):
                raise ModelError("dec.status partial replacement needs later active decisions")
            contents.add(pending[target]["content"].strip())
        for row in retained:
            if not isinstance(row, dict) or row.keys() != {
                "ref",
                "content",
                "old_quote",
                "change_quotes",
            }:
                raise ModelError("dec.status invalid retained statement")
            ref, content, quote = row["ref"], row["content"], row["old_quote"]
            if (
                not _text(ref)
                or ref in prior
                or ref in pending
                or ref in result
                or not _text(content)
                or content.strip() in contents
                or count_units(content) > LIMITS.decision
                or not _witnesses(source, quote, allow_support=True)
            ):
                raise ModelError("dec.status unsupported or duplicate retained statement")
            _check_quotes(row["change_quotes"], pending, targets)
            # Only compare explicit, like-for-like units. Other conversions and scope
            # exclusions require the in-request coverage check in dec.status.
            cited = _measures(quote)
            for value, unit in _measures(content):
                if any(u == unit for _, u in cited) and (value, unit) not in cited:
                    raise ModelError("dec.status verify retained scope and value against old_quote")
            witness = "\n".join(
                [source["content"], quote, *(q["quote"] for q in row["change_quotes"])]
            )
            if unwitnessed_tokens(content, witness, check_numbers=False):
                raise ModelError("dec.status retained identifier lacks supporting evidence")
            contents.add(content.strip())
            result[ref] = {
                **({"subject": subject} if subject else {}),
                "old_id": key,
                "replaced_by": targets,
                "content": content.strip(),
                "old_quote": quote,
                "change_quotes": row["change_quotes"],
            }
    return result


def _stable_id(space: str, version: int, row: dict) -> str:
    # Local labels, model ordering and vectors must not affect retry identity.
    payload = json.dumps(
        [
            space,
            row["old_id"],
            version,
            row["replaced_by"],
            row["content"],
            row["old_quote"],
            row["change_quotes"],
        ],
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return stable_entry_id("decision", f"retained:{payload}")


def _source_version(snapshot: dict, key: str) -> int:
    # A draft archived on its first insert starts at the same version as any
    # other new entry. It must stay out of the snapshot used for replay checks.
    return snapshot[key][2] if key in snapshot else 1


def materialize_retained(
    space: str, retained: dict, by_label: dict, snapshot: dict, rows: dict
) -> dict:
    """Translate local references, including refs targeted by an unresolved conflict."""
    saved = {}
    for ref, item in retained.items():
        old = by_label[item["old_id"]]
        targets = sorted(by_label[t] for t in item["replaced_by"])
        row = {
            **item,
            "old_id": old,
            "replaced_by": targets,
            "change_quotes": sorted(
                ({"id": by_label[q["id"]], "quote": q["quote"]} for q in item["change_quotes"]),
                key=lambda q: q["id"],
            ),
        }
        key = _stable_id(space, _source_version(snapshot, old), row)
        if ref in by_label or key in snapshot or key in rows or key in saved:
            raise ModelError("dec.status duplicate retained decision")
        by_label[ref] = key
        saved[key] = {"id": key, **row}
    return saved


def _verify_plan(space: str, batch: dict, prior: list[dict]) -> None:
    """Check both sides again against the locked prior and the validated Episode drafts."""
    groups = {}
    for key, row in batch["retained"].items():
        old = row["old_id"]
        if (
            (old not in batch["snapshot"] and old not in batch["rows"])
            or key != row["id"]
            or key != _stable_id(space, _source_version(batch["snapshot"], old), row)
        ):
            raise ModelError("dec.status changed retained decision")
        group = groups.setdefault(
            old, {"old_id": old, "replaced_by": row["replaced_by"], "retained": []}
        )
        if row["replaced_by"] != group["replaced_by"]:
            raise ModelError("dec.status inconsistent replacement targets")
        group["retained"].append(
            {
                "ref": key,
                "content": row["content"],
                "old_quote": row["old_quote"],
                "change_quotes": row["change_quotes"],
            }
        )
    new = [r for k, r in batch["rows"].items() if k not in batch["snapshot"]]
    validate_partials(list(groups.values()), prior, new, batch["updates"])


def prepare_retained(
    cur: Any, space: str, batch: dict, prior: list[dict], incoming: dict
) -> tuple[dict, dict]:
    """Build active rows plus backward links on their archived parents, inside the Space lock."""
    groups = {r["old_id"] for r in batch["retained"].values()}
    # Incoming rows have passed their witness checks and have real Topic IDs.
    parents = {key: incoming[key] for key in groups if key in incoming}
    if existing := groups - parents.keys():
        cur.execute(sql.RETAINED_DECISION_PARENTS, (space, sorted(existing)))
        parents.update({r["id"]: r for r in cur.fetchall()})
    if parents.keys() != groups:
        raise ModelError("dec.status missing retained source")
    # The locked parent supplies the same supporting quotes used at planning time.
    _verify_plan(
        space,
        batch,
        [{**r, "extra": parents[r["id"]]["extra"]} if r["id"] in parents else r for r in prior],
    )
    links = {}
    pending = {}
    for key, row in batch["retained"].items():
        old = row["old_id"]
        parent = parents[old]
        if decision_subject(row) != decision_subject(parent):
            raise ModelError("dec.status changed retained subject")
        links.setdefault(old, {"replaced_by": row["replaced_by"], "retained_ids": []})[
            "retained_ids"
        ].append(key)
        evidence = []
        for q in row["change_quotes"]:
            draft = batch["rows"][q["id"]]
            source = draft["extra"]["sources"][0]
            if (
                source.get("quote") != draft["quote"]
                or source.get("message_id") != draft["extra"]["source_refs"][0]["message_id"]
            ):
                raise ModelError("dec.status inconsistent change source")
            evidence.append({**q, "chat_time": str(draft["chat_time"]), "source": source})
        effective = max((q["chat_time"] for q in evidence), key=time_key)
        derivation = {
            "old_id": old,
            "old_version": _source_version(batch["snapshot"], old),
            "old_quote": row["old_quote"],
            "change_quotes": evidence,
            "effective_time": effective,
        }
        extra = parent["extra"]
        # Preserve full raw quotes and previous edits. A later partial replacement
        # may cite a different span or further narrow an already-derived scope.
        inherited = {
            name: extra[name]
            for name in (
                "decision_mode",
                "subject",
                "episode_id",
                "category",
                "origin",
                "source_refs",
                "citations",
                "agent_citations",
                "user_labels",
                "sources",
                "source",
                "anchor_keys",
                "scope_from",
                "scope_quote",
            )
            if name in extra
        }
        pending[key] = {
            "topic_ids": parent["topic_ids"],
            "user_ids": parent["user_ids"],
            "chat_time": parent["chat_time"],
            "content": row["content"],
            "embedding": row.get("embedding"),
            "extra": {
                **inherited,
                "retained_from": old,
                "replaced_by": row["replaced_by"],
                "old_quote": row["old_quote"],
                "change_quotes": evidence,
                "retained_history": [*extra.get("retained_history", []), derivation],
                "effective_time": effective,
            },
        }
    return pending, links
