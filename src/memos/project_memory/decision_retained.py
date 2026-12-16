"""Validate and persist the still-effective parts of a superseded Decision."""

from __future__ import annotations

import json
import re

from decimal import Decimal
from typing import Any

from memos.project_dbs import sql
from memos.project_dbs.postgres_writer import stable_entry_id

from .add_evidence import unwitnessed_tokens
from .add_limits import LIMITS, count_units
from .judge import ModelError
from .types import time_key


_CONTINUITY = re.compile(
    r"\b(?:unchanged|as[- ](?:is|before)|the same|"
    r"(?:keep|retain|maintain|preserve|use|follow)s? (?:the |their |its )?"
    r"(?:current|previous|existing|original|prior|same))\b"
    r"|不变|照旧|同前|(?:沿用|保持|维持|按)(?:原有|原来|现有|当前|之前|原先)",
    re.IGNORECASE,
)


# Recognize spelling variants without converting between units. A value from
# the newly changed scope must never serve as evidence for the old obligation.
_UNITS = {
    alias: names.split()[0]
    for names in (
        "ms msec millisecond milliseconds 毫秒",
        "s sec secs second seconds 秒",
        "min mins minute minutes 分钟",
        "h hr hrs hour hours 小时",
        "d day days 天 日",
        "week weeks 周",
        "month months 个月",
        "year years 年",
        "times time 次",
        "% percent ％",
        "bytes byte 字节",
        "kb",
        "mb",
        "gb",
        "tb",
        "kib",
        "mib",
        "gib",
        "tib",
    )
    for alias in names.split()
}
_QUANTITY = re.compile(
    r"(?<![a-zA-Z0-9_./])([+-]?\d+(?:\.\d+)?)"
    rf"(?:[\s-]*({'|'.join(_UNITS)})(?![a-zA-Z]))?",
    re.IGNORECASE,
)


def _quantities(text: str) -> set[tuple[Decimal, str]]:
    return {(Decimal(n), _UNITS.get(unit.lower(), "")) for n, unit in _QUANTITY.findall(text)}


def _scope_ids(text: str) -> set[str]:
    return {
        match[1]
        for match in _QUANTITY.finditer(text)
        if match[1].isdecimal()
        and not match[2]
        and not re.match(r"[a-zA-Z_/]", text[match.end() :])
    }


def _previous_scope_ids(source: dict) -> set[str]:
    # Planning uses _statement's projection. Commit rechecks the locked DB row.
    quotes = source.get("previous_changes") or [
        q["quote"]
        for change in source.get("retained_history") or []
        for q in change["change_quotes"]
    ]
    witnessed = {n for quote in quotes for n in _scope_ids(quote)}
    return witnessed & _scope_ids(source["content"])


def _check_retained_value(content: str, quote: str, changes: list[dict], source: dict) -> None:
    # A retained clause must stand alone. Check only its own old quote, since
    # the full old Decision can contain unrelated values in other clauses.
    old = _quantities(quote)
    retained = _quantities(content)
    if old and old.isdisjoint(retained) and (retained or _CONTINUITY.search(content)):
        raise ModelError(
            "dec.status retained content must be self-contained. State the unaffected "
            "scope and the original value with its unit from the old quote."
        )
    # A new scope can introduce a number (e.g. an account ID). It cannot
    # supply a replacement quantity, or turn an identifier into a measurement.
    additional = retained - old
    if additional:
        scope_numbers = {n for q in changes for n, unit in _quantities(q["quote"]) if not unit}
        scope_numbers.update(Decimal(n) for n in _previous_scope_ids(source) & _scope_ids(content))
        if any(unit or n not in scope_numbers for n, unit in additional):
            raise ModelError(
                "dec.status retain only values and units from the old quote. "
                "Use change quotes only to identify the excluded scope."
            )


def _measured_clause(text: str) -> str | None:
    """Detect direct restatements of a changed rule with a different measurement.

    Keep exclusions, unqualified numbers (e.g. client IDs) and other qualifiers.
    The independent scope review handles paraphrases and non-numeric rules.
    """
    # Multiple quantities may themselves distinguish the applicable ranges.
    if sum(bool(m[2]) for m in _QUANTITY.finditer(text)) != 1:
        return None
    clause = _QUANTITY.sub(lambda m: "#" if m[2] else m[0], text.casefold())
    clause = re.sub(r"\b(?:has|have|uses?|retains?|keeps?)\s+(?:(?:a|an|the)\s+)?(?=#)", "", clause)
    clause = re.sub(r"(?:改为|调整为|保持|维持)\s*(?=#)", "", clause)
    return " ".join(clause.strip(" .。").split())


def _text(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\x00" not in value


def _witnesses(row: dict, quote: Any) -> bool:
    return _text(quote) and quote in (row.get("quote") or row.get("child_quote") or "")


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
        effective = time_key(source.get("effective_time") or source["chat_time"])
        contents = {source["content"].strip()}
        replaced_clauses = set()
        for target in targets:
            replaced_at = time_key(pending[target]["chat_time"])
            if (
                changes.get(target, {}).get("status") != 0
                or replaced_at < effective
                or (key in pending and replaced_at == effective)
            ):
                raise ModelError("dec.status partial replacement needs later active decisions")
            contents.add(pending[target]["content"].strip())
            if clause := _measured_clause(pending[target]["content"]):
                replaced_clauses.add(clause)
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
                or not _witnesses(source, quote)
            ):
                raise ModelError("dec.status unsupported or duplicate retained statement")
            _check_quotes(row["change_quotes"], pending, targets)
            _check_retained_value(content, quote, row["change_quotes"], source)
            if _measured_clause(content) in replaced_clauses:
                raise ModelError("dec.status retained scope repeats a changed rule")
            # An excluded path or account number may first appear in the change.
            # Only the verified spans may introduce new identifiers.
            witness = "\n".join(
                [source["content"], quote, *(q["quote"] for q in row["change_quotes"])]
            )
            if unwitnessed_tokens(content, witness):
                raise ModelError("dec.status retained value lacks supporting evidence")
            contents.add(content.strip())
            result[ref] = {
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


def _verify_plan(space: str, batch: dict, prior: list[dict]) -> dict:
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
    return groups


def prepare_retained(
    cur: Any, space: str, batch: dict, prior: list[dict], incoming: dict
) -> tuple[dict, dict]:
    """Build active rows plus backward links on their archived parents, inside the Space lock."""
    groups = _verify_plan(space, batch, prior)
    # Incoming rows have passed their witness checks and have real Topic IDs.
    parents = {key: incoming[key] for key in groups if key in incoming}
    if existing := groups.keys() - parents.keys():
        cur.execute(sql.RETAINED_DECISION_PARENTS, (space, sorted(existing)))
        parents.update({r["id"]: r for r in cur.fetchall()})
    if parents.keys() != groups.keys():
        raise ModelError("dec.status missing retained source")
    links = {}
    pending = {}
    for key, row in batch["retained"].items():
        old = row["old_id"]
        parent = parents[old]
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
