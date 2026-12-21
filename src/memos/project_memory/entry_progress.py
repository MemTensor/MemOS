"""Operation-level progress shared by attached Episode and detached Formation writes."""

from __future__ import annotations

from typing import Any


def _failed_drafts(changeset: dict, failures: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The drafts behind the entries that failed, one item per draft, with a reason."""
    reasons: dict[str, str] = {}
    for failure in failures:
        reason = failure.get("reason") or "entry_failed"
        for entry_id in failure.get("entry_ids") or []:
            reasons.setdefault(entry_id, reason)
    out: dict[str, dict[str, Any]] = {}
    for draft_id, written in (changeset.get("draft_entries") or {}).items():
        entries = written.get("entries") or []
        reason = next((reasons[entry] for entry in entries if entry in reasons), None)
        if reason is None:
            continue
        out[draft_id] = {
            "draft_id": draft_id,
            "kind": written.get("kind") or "entry",
            "reason": reason,
        }
    return list(out.values())


def _mark_committed(
    plan: dict,
    failed_ids: set[str],
    written: dict | None = None,
    failed_entries: set[str] | None = None,
    required: set[str] | None = None,
    *,
    only_written: bool = False,
) -> dict:
    """Mark every plan draft except the failed ones as committed (S2 only repairs those)."""
    for topic, episode in [
        (a["topic"]["id"] if "topic" in a else None, ep)
        for a in plan.get("assignments", [])
        for ep in a["episodes"]
    ] or ([(None, plan["staging_episode"])] if plan.get("staging_episode") else []):
        for draft in episode.get("drafts") or []:
            did = draft.get("draft_id")
            if only_written and did not in (written or {}):
                continue
            item = (written or {}).get(did, {})
            if draft.get("committed") and topic and topic not in item.get("owners", {}):
                continue
            draft["committed"] = did not in failed_ids
            if item.get("unresolved"):
                continue
            if not draft["committed"] and item.get("entries"):
                # A shared draft may have a distinct operation on each Topic.
                owners = item.get("owners", {})
                if owners:
                    local = set(owners.get(topic, item["entries"]))
                    if not local.intersection(failed_entries or ()):
                        draft["committed"] = True
                        continue
                entries = set(item["entries"])
                failed = entries.intersection(failed_entries or ())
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
    )
    for a in plan.get("assignments", []):
        a["overview_done"] = a["topic"]["id"] not in changes.get("pending_overviews", [])
        a.pop("metadata", None)
    return plan
