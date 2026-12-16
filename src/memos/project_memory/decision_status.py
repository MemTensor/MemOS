"""Decision mode A. Select affected history, then decide linked changes together.

Body, author and chat time belong to the original statement. Only the status and
its provenance change. The active parent is a projection for project_dbs readers.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from memos.log import get_logger
from memos.project_dbs import sql
from memos.project_dbs.postgres_writer import stable_entry_id

from .add_limits import LIMITS, count_units
from .add_store import json_value
from .config import decision_partial_enabled, decision_selection_enabled, decision_status_top_k
from .decision_prompts import RETAINED_SCOPE, status_prompt
from .decision_recall import prepare_vectors, retrieve, retrieve_candidates, status_guard
from .decision_retained import materialize_retained, validate_partials
from .decision_select import select_decisions
from .entry_recall import _draft_anchor_keys
from .judge import ModelError, ModelHub, answered_yes, noul, to_json_text
from .types import time_key


if TYPE_CHECKING:
    from collections.abc import Callable


PROMPT = status_prompt(grouped=False, partial=False)
logger = get_logger(__name__)
ACTIVE, ARCHIVED, CONFLICT = 0, 1, 2
_REVIEW_CHARS = 32000


def _review_pairs(groups: list[dict], old: list[dict]) -> set[frozenset[str]]:
    """An objection inherits the edges of the decision it concerns."""
    parents = {r["id"]: r.get("parent_decision_id") for r in old if r["status"] == CONFLICT}
    pairs = set()
    for group in groups:
        for match in group["matches"]:
            targets = {item["id"] for item in match["old"]}
            targets.update(key for key, parent in parents.items() if parent in targets)
            for target in targets.union(match["related_new"]):
                pairs.add(frozenset((match["new_id"], target)))
    return pairs


def judge_batch(
    hub: ModelHub,
    old: list[dict],
    new: list[dict],
    *,
    groups: list[dict] | None = None,
    retained: dict | None = None,
) -> dict[str, dict]:
    """Validate the complete result before it can reach a write transaction."""
    if not new:
        return {}
    inputs = {"existing_decisions": old, "new_decisions": new}
    if groups is not None:
        inputs.update(_shared_sources(new))
    known = {r["id"]: r for r in old + new}
    pending = {r["id"] for r in new}
    pairs = None
    if groups is not None:
        inputs["groups"] = groups
        pairs = _review_pairs(groups, old)
    prompt = status_prompt(grouped=groups is not None, partial=retained is not None)
    disputed_splits: set[str] = set()
    for attempt in range(2):
        result = hub.write("dec.status", prompt, inputs)
        if isinstance(result, dict) and result.get("needs_evidence"):
            raise ModelError("dec.status requested missing evidence")
        try:
            # Publish only the successful attempt. A rejected plan must not leave
            # derived rows in the caller's output, even if the next reply differs.
            parts = {} if retained is not None else None
            changes = _validated_status(result, old, new, known, pending, pairs, parts)
            for key in disputed_splits:
                if changes.get(key, {}).get("status") == ARCHIVED and not any(
                    p["old_id"] == key for p in (parts or {}).values()
                ):
                    raise ModelError("dec.status retry dropped an unverified retained scope")
            if parts and retained is not None:
                _review_retained(hub, known, parts)
                retained.update(parts)
            return changes
        except ModelError as exc:
            if attempt or not (groups is not None or retained is not None):
                raise
            # A retry cannot turn a rejected split into a silent full retirement.
            splits = result.get("partial_replacements") if isinstance(result, dict) else None
            if isinstance(splits, list):
                disputed_splits = {
                    p["old_id"]
                    for p in splits
                    if isinstance(p, dict) and isinstance(p.get("old_id"), str)
                }
            # Retry only a malformed plan. No update has been published or applied.
            prompt = prompt.replace(
                "[user]", f"Correct the previous validation error: {exc}\n[user]"
            )
            inputs = {"validation_error": str(exc), **inputs}
    raise AssertionError("unreachable")


def _review_retained(hub: ModelHub, known: dict, parts: dict) -> None:
    """Check coverage per parent, including every replacement and surviving clause."""
    state = {}
    for part in parts.values():
        key = part["old_id"]
        if key not in state:
            state[key] = {
                "original": known[key],
                "replacements": [known[k] for k in part["replaced_by"]],
                "retained": [],
            }
        state[key]["retained"].append(part["content"])
    questions = {key: noul(RETAINED_SCOPE.format(key=key)) for key in state}
    answers = hub.judge("dec.retained", state, questions)
    for key in state:
        if not answered_yes(answers, key, default=False):
            raise ModelError(f"dec.status verify retained scope and coverage for {key}")


def _shared_sources(new: list[dict]) -> dict:
    """Include repeated source messages just once, without losing their exact text."""
    texts = [r.get("source_message") for r in new if r.get("source_message")]
    shared = {t: f"s{i}" for i, t in enumerate(dict.fromkeys(texts)) if texts.count(t) > 1}
    if not shared:
        return {}
    records = []
    for item in new:
        row = item.copy()
        if row.get("source_message") in shared:
            row["source_ref"] = shared[row.pop("source_message")]
        records.append(row)
    return {"new_decisions": records, "sources": {key: t for t, key in shared.items()}}


def _validated_status(result, old, new, known, pending, pairs, retained) -> dict:
    if not isinstance(result, dict) or not isinstance(result.get("updates"), list):
        raise ModelError("dec.status needs an updates array")
    changes = {}
    fields = {"id", "status", "target_id", "reason", "scope_from", "scope_quote"}
    for item in result["updates"]:
        if not isinstance(item, dict) or item.keys() - fields:
            raise ModelError("dec.status invalid update fields")
        key, status = item.get("id"), item.get("status")
        reason = item.get("reason")
        if (
            not isinstance(key, str)
            or key not in known
            or key in changes
            or type(status) is not int
            or status not in (ACTIVE, ARCHIVED, CONFLICT)
            or not isinstance(reason, str)
            or not reason.strip()
            or len(reason) > 500
        ):
            raise ModelError("dec.status invalid id, duplicate, status or reason")
        changes[key] = item.copy()
    if pending - changes.keys():
        raise ModelError("dec.status missing new decisions")
    if (
        retained is not None
        and "partial_replacements" not in result
        and any(c["status"] == ARCHIVED for c in changes.values())
    ):
        raise ModelError("dec.status specify partial_replacements, or [] for full replacement")
    raw = result.get("partial_replacements", [])
    if retained is None and raw:
        raise ModelError("dec.status unexpected partial replacement")
    parts = validate_partials(raw, old, new, changes) if retained is not None else {}
    replacements = {}
    for part in parts.values():
        parent = part["old_id"]
        replacements[parent] = part["replaced_by"]
        if pairs is not None and any(
            frozenset((parent, key)) not in pairs for key in part["replaced_by"]
        ):
            raise ModelError("dec.status unselected replacement")
    for row in old:
        if (
            row["status"] == CONFLICT
            and row["parent_decision_id"] in changes
            and row["id"] not in changes
        ):
            raise ModelError("dec.status missing resolution for a displaced conflict")
    for key, item in changes.items():
        target, status = item.get("target_id"), item["status"]
        if target is not None and not isinstance(target, str):
            raise ModelError("dec.status invalid target id")
        prior = known[key]
        parent = prior.get("parent_decision_id")
        if target in parts:
            if (
                key in pending
                or prior["status"] != CONFLICT
                or "scope_from" in item
                or "scope_quote" in item
                or parent != parts[target]["old_id"]
                or status == ACTIVE
            ):
                raise ModelError("dec.status only displaced objections can target retained content")
            if time_key(prior["chat_time"]) > max(
                time_key(known[k]["chat_time"]) for k in replacements[parent]
            ):
                raise ModelError("dec.status cannot redirect a newer objection")
            continue
        if pairs is not None and target and frozenset((key, target)) not in pairs:
            raise ModelError("dec.status unselected decision pair")
        if key not in pending:
            replaced = changes.get(parent)
            ongoing = (
                status == CONFLICT
                and prior["status"] == CONFLICT
                and replaced
                and (replaced.get("target_id") == target or target in replacements.get(parent, ()))
            )
            if target not in pending or (status != ARCHIVED and not ongoing):
                raise ModelError("dec.status existing changes need a new superseding decision")
        if "scope_from" in item or "scope_quote" in item:
            source, quote = item.get("scope_from"), item.get("scope_quote")
            if (
                status != ACTIVE
                or key not in pending
                or not isinstance(source, str)
                or source in pending
                or source not in known
                or known[source]["status"] != ACTIVE
                or changes.get(source, {}).get("target_id") != key
                or changes[source]["status"] != ARCHIVED
                or not isinstance(quote, str)
                or not quote.strip()
                or quote not in known[source]["content"]
                or count_units(_scoped(known[key]["content"], quote)) > LIMITS.decision
            ):
                # Invalid optional context cannot introduce facts or invalidate a
                # complete status update. Structural and link checks still run.
                item.pop("scope_quote", None)
                item.pop("scope_from", None)
                item["scope_omitted"] = True
        if status == ACTIVE:
            if target is not None:
                raise ModelError("dec.status active decision cannot have a target")
            continue
        if (
            not isinstance(target, str)
            or key == target
            or target not in known
            or changes.get(target, known[target])["status"] != ACTIVE
        ):
            raise ModelError("dec.status target must be another final active decision")
        if (status == ARCHIVED or key not in pending) and time_key(
            prior.get("effective_time") or prior["chat_time"]
        ) > time_key(known[target].get("effective_time") or known[target]["chat_time"]):
            raise ModelError("dec.status an older event cannot retire a newer one")
    if retained is not None:
        retained.update(parts)
    return changes


def _scoped(content: str, quote: str | None) -> str:
    """Only a verified literal span may be added to a new statement, once at insertion."""
    return f"[Scope: {quote}] {content}" if quote else content


def _read(
    cur: Any, space: str, ids: list[str], *, lock: bool = False, selected: list[str] | None = None
) -> list[dict]:
    # Include same-id archived rows only for idempotent replay, never in the prompt.
    cur.execute(
        sql.decision_statements(lock=lock),
        (space, selected is None, ids + (selected or [])),
    )
    return cur.fetchall()


def _snapshot(rows: list[dict]) -> dict:
    return {r["id"]: (r["status"], r["parent_decision_id"], r["version"]) for r in rows}


def _statement(r: dict) -> dict:
    exclusions = [
        q["quote"] for change in r.get("retained_history") or [] for q in change["change_quotes"]
    ]
    return {
        **({"previous_changes": exclusions} if exclusions else {}),
        "id": r["id"],
        "content": r["content"],
        "user_ids": r["user_ids"],
        "chat_time": str(r["chat_time"]),
        **({"effective_time": str(r["effective_time"])} if r.get("effective_time") else {}),
        "author_name": r.get("author_name") or ", ".join(r["user_ids"]),
        "author_role": r.get("author_role"),
        **({"source_message": r["source_message"]} if r.get("source_message") else {}),
        "quote": r.get("quote") or r.get("child_quote"),
        "status": r.get("status"),
        "parent_decision_id": r.get("parent_decision_id"),
    }


def _decision_sources(ep: dict, draft: dict) -> list[dict]:
    """Keep the primary source first, then the member messages supporting its values."""
    primary = {"ref": draft["source_refs"][0], "quote": draft["quote"]}
    supporting = [
        item for item in draft.get("evidence", []) if item.get("kind") == "member_context"
    ]
    return [
        {
            "message_id": item["ref"]["message_id"],
            "author_name": draft.get("author_name") or draft["authors"][0],
            "author_role": draft.get("author_role"),
            "episode_id": ep.get("id"),
            "quote": item["quote"],
            "conversation_id": ep.get("conversation_id"),
            "user_ids": draft["authors"],
        }
        for item in [primary, *supporting]
    ]


def _collect(space: str, assignments: list[dict], *, with_anchors: bool = False) -> dict[str, dict]:
    rows = {}
    for assignment in assignments:
        for ep in assignment["episodes"]:
            for d in ep["drafts"]:
                if d["kind"] != "decision" or d.get("committed"):
                    continue
                if time_key(d.get("chat_time")) == float("-inf"):
                    raise ModelError("dec.status requires a valid source time")
                key = stable_entry_id("decision", f"status:{space}:{ep['id']}:{d['draft_id']}")
                name = d.get("author_name") or d["authors"][0]
                role = d.get("author_role")
                row = rows.setdefault(
                    key,
                    {
                        "id": key,
                        "episode_id": ep["id"],
                        "draft_id": d["draft_id"],
                        "topic_ids": [],
                        "content": d["content"],
                        "chat_time": d["chat_time"],
                        "user_ids": d["authors"],
                        "author_name": name,
                        "author_role": role,
                        "source_message": d.get("message_text") or d["quote"],
                        "quote": d["quote"],
                        "extra": {
                            "decision_mode": "all",
                            "episode_id": ep["id"],
                            "category": d.get("category"),
                            "origin": d.get("origin"),
                            "source_refs": d["source_refs"],
                            "citations": d.get("citations", []),
                            "agent_citations": d.get("agent_citations", []),
                            "user_labels": {
                                d["authors"][0]: d.get("author_name") or d["authors"][0]
                            },
                            "sources": _decision_sources(ep, d),
                        },
                    },
                )
                if with_anchors and "anchor_keys" not in row["extra"]:
                    row["extra"]["anchor_keys"] = _draft_anchor_keys(d, ep)
                if (
                    not assignment.get("topicless")
                    and assignment["topic"]["id"] not in row["topic_ids"]
                ):
                    row["topic_ids"].append(assignment["topic"]["id"])
    return rows


def _review_batches(groups: list[dict], known: dict):
    """Pack only whole connected components. Do not truncate shared evidence."""
    batch, size = [], 0
    for group in groups:
        records = [known[k] for k in group["old_ids"] + group["new_ids"]]
        chars = len(to_json_text([group, records]))
        if batch and size + chars > _REVIEW_CHARS:
            yield batch
            batch, size = [], 0
        batch.append(group)
        size += chars
    if batch:
        yield batch


def _route(
    hub: ModelHub,
    old: list[dict],
    new: list[dict],
    candidates: dict | None,
    retained: dict | None,
) -> tuple[dict, set[str]]:
    """Skip status only for positively verified, independent drafts."""
    if not new:
        return {}, set()
    direct, groups = select_decisions(hub, old, new, candidates)
    pending = {r["id"] for r in new}
    routed = [*direct, *(k for g in groups for k in g["new_ids"])]
    if len(routed) != len(pending) or set(routed) != pending:
        raise ModelError("dec.select incomplete or overlapping routes")
    changes = {
        k: {
            "id": k,
            "status": ACTIVE,
            "target_id": None,
            "reason": "Independent addition confirmed by dec.select.",
        }
        for k in direct
    }
    known = {r["id"]: r for r in old + new}
    calls = 0
    for calls, batch in enumerate(_review_batches(groups, known), 1):
        prior = {k for g in batch for k in g["old_ids"]}
        drafts = {k for g in batch for k in g["new_ids"]}
        parts = {} if retained is not None else None
        updates = judge_batch(
            hub,
            [r for r in old if r["id"] in prior],
            [r for r in new if r["id"] in drafts],
            groups=batch,
            retained=parts,
        )
        if changes.keys() & updates.keys():
            raise ModelError("dec.select overlapping review groups")
        if parts:
            # Temporary refs are unique only within a single model response.
            names = {ref: f"batch{calls}:{ref}" for ref in parts}
            retained.update({names[k]: val for k, val in parts.items()})
            for update in updates.values():
                if update.get("target_id") in names:
                    update["target_id"] = names[update["target_id"]]
        changes.update(updates)
    logger.info(
        "dec.select new=%d direct=%d old=%d selected=%d groups=%d status_calls=%d retained=%d",
        len(new),
        len(direct),
        len(old),
        sum(len(g["old_ids"]) for g in groups),
        len(groups),
        calls,
        len(retained or {}),
    )
    return changes, set(direct)


def plan_status(
    store: Any,
    hub: ModelHub,
    space: str,
    assignments: list[dict],
    *,
    embedder: Callable | None = None,
) -> dict | None:
    limit = decision_status_top_k()
    rows = _collect(space, assignments, with_anchors=bool(limit))
    if not rows:
        return None
    if store is None:
        raise ValueError("Full-space decision judgment requires a PostgresAddStore")
    selection = candidates = None
    use_judge = decision_selection_enabled()
    extra = {}
    if limit:
        prepare_vectors(store, space, rows, embedder)
    with store.transaction(readonly=True) as cur:
        if limit:
            cur.execute(sql.REPEATABLE_READ)
            guard = status_guard(cur, space, list(rows))
            args = (cur, store.text_search_config, space, rows, limit, guard)
            if use_judge:
                selection, stats, candidates = retrieve_candidates(*args)
            else:
                selection, stats = retrieve(*args)
            extra["guard"] = guard
            for key, row in rows.items():
                if key not in (guard["replay"] or []):
                    row["extra"]["status_recall"] = stats
        prior = _read(cur, space, list(rows), selected=selection)
    snapshot = _snapshot(prior)
    old = [
        _statement(r)
        for r in prior
        if r["status"] != ARCHIVED and (selection is None or r["id"] in selection)
    ]
    new = sorted(
        (_statement(r) for r in rows.values() if r["id"] not in snapshot),
        key=lambda r: (time_key(r["chat_time"]), r["id"]),
    )
    # Short prompt-local ids avoid copying UUIDs and grant no access to arbitrary rows.
    keys = [r["id"] for r in old + new]
    labels = {k: f"d{i}" for i, k in enumerate(keys)}
    by_label = {v: k for k, v in labels.items()}
    for r in old + new:
        r["id"] = labels[r["id"]]
        r["parent_decision_id"] = labels.get(r["parent_decision_id"])
    retained = {} if decision_partial_enabled() else None
    if use_judge:
        links = (
            None
            if candidates is None
            else {
                labels[k]: [labels[prior] for prior in ids]
                for k, ids in candidates.items()
                if k in labels and k not in snapshot
            }
        )
        changes, direct = _route(hub, old, new, links, retained)
        for r in new:
            label = r["id"]
            row = rows[by_label[label]]
            row["extra"]["status_route"] = "direct" if label in direct else "review"
    else:
        changes = judge_batch(hub, old, new, retained=retained)
    if retained:
        extra["retained"] = materialize_retained(space, retained, by_label, snapshot, rows)
    updates = {
        by_label[i]: {
            "status": c["status"],
            "reason": c["reason"],
            "target_id": by_label.get(c.get("target_id")),
        }
        for i, c in changes.items()
    }
    new_ids = {r["id"] for r in new}
    for label, change in changes.items():
        if change["status"] == ARCHIVED and change["target_id"] in new_ids:
            successor = rows[by_label[change["target_id"]]]
            successor["extra"].setdefault("supersedes", []).append(by_label[label])
        if change.get("scope_omitted") and label in new_ids:
            rows[by_label[label]]["extra"]["scope_omitted"] = True
        if "scope_from" in change:
            row = rows[by_label[label]]
            row["extra"].update(
                scope_from=by_label[change["scope_from"]], scope_quote=change["scope_quote"]
            )
            row["content"] = _scoped(row["content"], change["scope_quote"])
            row.pop("embedding", None)  # A scope addition changes the text to be indexed.
    return {"snapshot": snapshot, "rows": rows, "updates": updates, **extra}


def _metadata(change: dict, split: dict | None) -> dict:
    return {
        **({"partial_replacement": split} if split else {}),
        "status_reason": change["reason"],
        "status_updated_by": change["target_id"],
        "reason": change["reason"],
    }


def apply_status(cur: Any, space: str, batch: dict, ids: dict, scoped: dict) -> set[str]:
    """Write under the Space lock and return Topics whose ranking signals may have changed."""
    from .add_merge import VersionConflictError
    from .decision_retained import prepare_retained

    rows = batch["rows"]
    selection = None
    if "guard" in batch:
        if status_guard(cur, space, list(rows)) != batch["guard"]:
            raise VersionConflictError("dec.status candidates changed during judgment")
        selection = list(batch["snapshot"])
    prior = _read(cur, space, list(rows), lock=True, selected=selection)
    if _snapshot(prior) != batch["snapshot"]:
        raise VersionConflictError("dec.status Space changed during judgment")
    changes = batch["updates"].copy()
    affected = {t for r in prior if r["id"] in changes for t in r.get("topic_ids", ())}
    active = {r["id"]: r["content"] for r in prior if r["status"] == ACTIVE}
    pending = {}
    for key, r in rows.items():
        ep = scoped.get(r["episode_id"])
        quote = r["extra"].get("scope_quote")
        if quote is not None:
            source = r["extra"].get("scope_from")
            if (
                not quote
                or quote not in active.get(source, "")
                or changes.get(source, {}).get("target_id") != key
                or changes[source]["status"] != ARCHIVED
            ):
                raise VersionConflictError("dec.status inherited scope lost its witness")
        if not ep or not any(
            d["draft_id"] == r["draft_id"]
            and d["kind"] == "decision"
            and _scoped(d["content"], quote) == r["content"]
            and (d.get("message_text") or d["quote"]) == r["source_message"]
            and d.get("author_role") == r["author_role"]
            and r["extra"]["sources"][0].get("author_role") == r["author_role"]
            and r["extra"]["sources"][0].get("author_name") == r["author_name"]
            and r["extra"]["sources"][0].get("quote") == d["quote"]
            and r["extra"]["sources"][0].get("message_id") == d["source_refs"][0]["message_id"]
            and r["extra"]["sources"][1:] == _decision_sources(ep, d)[1:]
            and (d.get("author_name") or d["authors"][0]) == r["author_name"]
            and d["quote"] == r["quote"]
            and d["authors"] == r["user_ids"]
            and time_key(d["chat_time"]) == time_key(r["chat_time"])
            and d["source_refs"] == r["extra"]["source_refs"]
            for d in ep["drafts"]
        ):
            raise VersionConflictError("dec.status draft no longer matches committed evidence")
        topics = [ids[t] for t in r["topic_ids"]]
        if key in batch["snapshot"]:
            # Formation re-files staged statements, including ones since superseded.
            if topics:
                affected.update(topics)
                cur.execute(
                    sql.BIND_DECISION_TOPICS,
                    (space, key, topics, topics),
                )
            continue
        pending[key] = {**r, "topic_ids": topics}
    links = {}
    if batch.get("retained"):
        try:
            retained, links = prepare_retained(cur, space, batch, prior, pending)
        except ModelError as exc:
            raise VersionConflictError("dec.status retained decision lost its witness") from exc
        pending.update(retained)
        for key, row in retained.items():
            changes[key] = {
                "status": ACTIVE,
                "target_id": None,
                "reason": changes[row["extra"]["retained_from"]]["reason"],
            }
    # Insert active parents first, including those targeted by an existing conflict.
    for key, r in sorted(pending.items(), key=lambda kv: changes[kv[0]]["status"]):
        affected.update(r["topic_ids"])
        c = changes[key]
        metadata = _metadata(c, links.get(key))
        cur.execute(
            sql.INSERT_DECISION,
            (
                key,
                space,
                r["topic_ids"],
                c["status"],
                c["target_id"],
                r["content"],
                r["chat_time"],
                r["user_ids"],
                json_value({**r["extra"], **metadata}),
                r.get("embedding"),
            ),
        )
    for key, c in changes.items():
        if key not in batch["snapshot"]:
            continue
        # Preserve archived history when replacing the parent. Each open conflict
        # has an explicit judgment, applied by its own update below.
        cur.execute(
            sql.REPARENT_DECISION_HISTORY,
            (c["target_id"], space, key),
        )
        metadata = _metadata(c, links.get(key))
        cur.execute(
            sql.UPDATE_DECISION_STATUS,
            (c["status"], c["target_id"], json_value(metadata), space, key),
        )
        if cur.rowcount != 1:
            raise VersionConflictError("dec.status lost the expected prior decision")
    # update_decision clears disputes using the parent's update_time as its fence.
    # Invalidate older edits once per surviving parent, even for child-only changes.
    parents = {change["target_id"] for change in changes.values() if change["status"] == CONFLICT}
    parents.update(
        row["parent_decision_id"]
        for row in prior
        if row["status"] == CONFLICT and row["id"] in changes
    )
    surviving = (parents & active.keys()) - changes.keys()
    if surviving:
        cur.execute(sql.TOUCH_DISPUTED_DECISIONS, (space, sorted(surviving)))
    return affected
