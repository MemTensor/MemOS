"""Operation-level progress shared by attached Episode and detached Formation writes."""

from __future__ import annotations

from typing import Any


def applies_to(failure: dict, draft_id: str) -> bool:
    """Legacy receipts only identify entries. New ones narrow this to their origin."""
    owners = failure.get("deferred_drafts") or failure.get("draft_ids")
    return not owners or draft_id in owners


def _index(failures: list[dict]) -> dict[str, list[dict]]:
    index = {}
    for failure in failures:
        for entry in failure.get("entry_ids", ()):
            index.setdefault(entry, []).append(failure)
    return index


def _failed_drafts(changeset: dict, failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Report just the operations that actually failed, even on a shared entry."""
    index = _index(failures)
    out = []
    for did, written in (changeset.get("draft_entries") or {}).items():
        failure = next(
            (
                f
                for eid in written.get("entries", ())
                for f in index.get(eid, ())
                if applies_to(f, did)
            ),
            None,
        )
        if failure is not None:
            out.append(
                {
                    "draft_id": did,
                    "kind": written.get("kind") or "entry",
                    "reason": failure.get("reason") or "entry_failed",
                }
            )
    return out


def _keep_edits(draft: dict, operations: list[dict]) -> None:
    """Persist the original, scoped edit instead of retrying a complete old card."""
    actions = {}
    for failure in operations:
        if edit := failure.get("decision_edit"):
            draft["decision_edit"] = edit
        actions.update(failure.get("experience_actions") or {})
    if actions:
        draft["experience_actions"] = actions


def _mark_committed(
    plan: dict,
    failed_ids: set[str],
    written: dict | None = None,
    failed_entries: set[str] | None = None,
    required: set[str] | None = None,
    *,
    only_written: bool = False,
    failures: list[dict] | None = None,
) -> dict:
    """Mark every plan draft except the failed ones as committed (S2 only repairs those)."""
    index = _index(failures or [])
    pending_routes = set(plan.get("pending_routes", ()))
    for topic, episode in [
        (a["topic"]["id"] if "topic" in a else None, ep)
        for a in plan.get("assignments", [])
        for ep in a["episodes"]
    ] or ([(None, plan["staging_episode"])] if plan.get("staging_episode") else []):
        for draft in episode.get("drafts") or []:
            did = draft.get("draft_id")
            if did in pending_routes or (only_written and did not in (written or {})):
                continue
            item = (written or {}).get(did, {})
            if draft.get("committed") and topic and topic not in item.get("owners", {}):
                continue
            draft["committed"] = did not in failed_ids
            if (
                "rejection_reason" in item
                and plan.get("attachment")
                and plan.get("episode_id") == item["episode_id"]
            ):
                # A sibling can retry after this lane is durably complete. Its next
                # preparation skips committed drafts, so keep the receipt data too.
                plan.setdefault("decision_skips", {})[did] = item
            owned = failed_entries or set()
            if failures is not None and not draft["committed"]:
                affected = [
                    f
                    for eid in item.get("entries", ())
                    for f in index.get(eid, ())
                    if applies_to(f, did)
                ]
                owned = {eid for f in affected for eid in f.get("entry_ids", ())}
                _keep_edits(draft, affected)
            if item.get("unresolved"):
                continue
            if not draft["committed"] and item.get("entries"):
                # A shared draft may have a distinct operation on each Topic.
                owners = item.get("owners", {})
                if owners:
                    local = set(owners.get(topic, item["entries"]))
                    if not local.intersection(owned):
                        draft["committed"] = True
                        continue
                entries = set(item["entries"])
                failed = entries.intersection(owned)
                committed = set(draft.get("committed_entry_ids", ()))
                draft["committed_entry_ids"] = sorted(committed | (entries - failed))
                if item.get("refresh_candidates"):
                    draft.pop("retry_entry_ids", None)
                else:
                    draft["retry_entry_ids"] = sorted(failed)
                draft["required_entry_ids"] = sorted(failed & (required or set()))
    return plan


def advance_plan(plan: dict, changes: dict, failures: list[dict]) -> dict:
    failed = {eid for f in failures for eid in f["entry_ids"]}
    written = changes.get("draft_entries", {})
    drafts = _failed_drafts(changes, failures)
    if failed - {eid for item in written.values() for eid in item["entries"]}:
        from .add_commit import EpisodeFenceError

        raise EpisodeFenceError("Missing source for failed entry")
    _mark_committed(
        plan,
        {d["draft_id"] for d in drafts},
        written,
        failed,
        {k for f in failures for k in f.get("required", [])},
        failures=failures,
    )
    for a in plan.get("assignments", []):
        a["overview_done"] = a["topic"]["id"] not in changes.get("pending_overviews", [])
        a.pop("metadata", None)
    return plan
