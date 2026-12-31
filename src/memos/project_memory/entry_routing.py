"""Route each verified draft within the Topics selected for its Episode."""

from __future__ import annotations

from memos.project_memory import config

from .add_algorithm import _terms
from .decision_evidence import decision_text


def entry_text(draft: dict) -> str:
    """Use the scope of a lesson, even when its short content only describes the fix."""
    if draft.get("kind") == "decision":
        return decision_text(draft)
    content = draft.get("content") or ""
    if draft.get("kind") != "experience":
        return content
    card = draft.get("card") or {}
    fields = [card.get(k) for k in ("task", "problem", "apply_conditions")]
    return "\n".join(dict.fromkeys([content, *(v for v in fields if isinstance(v, str) and v)]))


# Only a directly shared entry can be replicated. Scores alone never authorize fan-out.
_SHARED_CONFIDENCE = config.SHARED_ENTRY_CONFIDENCE


_Candidates = dict[str, tuple[dict, list[dict]]]


def entry_candidates(assignments: list[dict], enabled: frozenset[str] | None = None) -> _Candidates:
    """Index only drafts that would otherwise be copied to several Topics."""
    if len(assignments) < 2:
        return {}
    candidates: _Candidates = {}
    already_written = set()
    for group in assignments:
        for episode in group["episodes"]:
            for draft in episode.get("drafts", []):
                did = draft.get("draft_id")
                if not did or (enabled is not None and draft["kind"] not in enabled):
                    continue
                # Pre-upgrade retries can have one committed copy and one pending
                # operation. Leave their destinations to S4's per-copy progress.
                if draft.get("committed") or draft.get("committed_entry_ids"):
                    already_written.add(did)
                cited = set(draft.get("citations") or [])
                # Only an explicitly cited, bound resource can break a tie.
                verified = {
                    a.get("key")
                    for a in episode.get("anchors") or []
                    if a.get("observation_id") in cited
                    and a.get("trust") == "verified"
                    and a.get("operation_status") not in ("unknown", "failed")
                    and a.get("key")
                }
                _, topics = candidates.setdefault(did, ({**draft, "verified_keys": verified}, []))
                topics.append(group["topic"])
    return {
        did: item
        for did, item in candidates.items()
        if len(item[1]) > 1 and did not in already_written
    }


def entry_scores(rows: list[dict], matches: object) -> dict[str, tuple[float, str]]:
    """Validate local indices and require a literal, draft-specific witness for sharing."""
    if not isinstance(matches, list):
        return {}
    scores = {}
    seen = set()
    for match in matches:
        if not isinstance(match, dict):
            continue
        n = match.get("n")
        if type(n) is not int or not 1 <= n <= len(rows):
            continue
        draft = rows[n - 1]
        did = draft["draft_id"]
        if n in seen:
            scores.pop(did, None)
            continue
        seen.add(n)
        score = match.get("confidence")
        if type(score) not in (float, int) or not 0 <= score <= 1:
            continue
        witness = match.get("joint_object", "")
        if not isinstance(witness, str):
            continue
        witness = witness.strip()
        if witness and (len(witness) < 2 or witness not in draft["quote"]):
            continue
        scores[did] = (float(score), witness.casefold())
    return scores


def _route_terms(text: str) -> set[str]:
    # _terms keeps dots inside paths and identifiers. Ignore a trailing full stop.
    return {term.rstrip(".") for term in _terms(text) if term.strip(".")}


def choose_routes(
    candidates: _Candidates,
    scores: dict[str, dict[str, tuple[float, str]]],
    *,
    warnings: list[str] | None = None,
) -> dict[str, list[str]]:
    """Keep one destination unless the best match and each extra have distinct evidence."""
    routes = {}
    for did, (draft, topics) in candidates.items():
        content = entry_text(draft).casefold()
        text = _route_terms(content)
        quote = _route_terms(draft.get("quote") or "")
        context = _route_terms(draft.get("message_text") or "")
        ranked = []
        for topic in topics:
            tid = topic["id"]
            confidence, witness = scores.get(tid, {}).get(did, (0, ""))
            identity = _route_terms(
                " ".join(topic.get(k) or "" for k in ("topic_name", "deliverable", "topic_summary"))
            )
            # A quote can mention both "search service" and "export service".
            # Sharing the word "service" alone does not put both in the draft.
            if witness and (
                witness not in content or not (_route_terms(witness) & identity & text)
            ):
                confidence, witness = 0, ""
            if confidence < _SHARED_CONFIDENCE:
                witness = ""
            resources = set(topic.get("anchor_keys") or [])
            rank = (
                confidence,
                len(identity & text),
                len(identity & quote),
                len(resources.intersection(draft.get("verified_keys") or [])),
                len(identity & context),
            )
            ranked.append((rank, tid, witness))
        # The last resort must be repeatable on replay, even for pre-scoring plans.
        ranked.sort(key=lambda row: (tuple(-v for v in row[0]), row[1]))
        best, primary, proof = ranked[0]
        if len(ranked) > 1 and ranked[1][0] == best and not proof and warnings is not None:
            warnings.append(f"LOW_CONFIDENCE_ROUTE:{did}")
        routes[did] = [primary]
        if proof:
            used = [proof]
            for _, tid, witness in ranked[1:]:
                if witness and all(witness not in old and old not in witness for old in used):
                    routes[did].append(tid)
                    used.append(witness)
    return routes


def routed_assignments(plan: dict) -> list[dict]:
    """Project the S4 view without changing the complete drafts used for S3 validation."""
    groups = plan["assignments"]
    routes = {**plan.get("timeline_routes", {}), **plan.get("entry_routes", {})}
    # Pre-routing plans use the same single-Topic fallback as missing model scores.
    pending = set(plan.get("pending_routes", ()))
    missing = {
        did: item
        for did, item in entry_candidates(groups).items()
        if did not in routes and did not in pending
    }
    routes.update(choose_routes(missing, {}))
    if not routes:
        return list(groups)
    result = []
    for group in groups:
        tid = group["topic"]["id"]
        episodes = []
        for ep in group["episodes"]:
            drafts = [
                d
                for d in ep["drafts"]
                if d.get("draft_id") not in routes or tid in routes[d["draft_id"]]
            ]
            episodes.append({**ep, "drafts": drafts})
        result.append({**group, "episodes": episodes})
    return result


def record_scores(plan: dict, topic_id: str, scores: dict) -> set[str]:
    """Freeze each draft's destinations once all of its own candidates replied."""
    pending = set(plan.get("pending_routes", ()))
    if not pending:
        return set()
    collected = plan.setdefault("route_scores", {})
    # A retry for a stale header must not replace an earlier score.
    collected.setdefault(topic_id, scores)
    return _resolve_routes(plan, pending, collected)


def retain_pending_routes(plan: dict) -> None:
    """A pruned or isolated plan can wait only for its surviving multi-Topic drafts."""
    if not plan.get("pending_routes"):
        return
    targets = {a["topic"]["id"] for a in plan["assignments"]}
    pending = set(plan["pending_routes"]) & entry_candidates(plan["assignments"]).keys()
    scores = {
        tid: {did: value for did, value in rows.items() if did in pending}
        for tid, rows in plan.get("route_scores", {}).items()
        if tid in targets
    }
    plan["route_scores"] = scores
    # Deleting a target may itself make every remaining score available.
    _resolve_routes(plan, pending, scores)


def _resolve_routes(plan: dict, pending: set[str], collected: dict) -> set[str]:
    candidates = entry_candidates(plan["assignments"])
    ready = {
        did: candidate
        for did, candidate in candidates.items()
        if did in pending and all(topic["id"] in collected for topic in candidate[1])
    }
    for did, targets in choose_routes(ready, collected, warnings=plan["warnings"]).items():
        field = "timeline_routes" if ready[did][0]["kind"] == "timeline" else "entry_routes"
        plan.setdefault(field, {})[did] = targets
    unresolved = pending - ready.keys()
    if unresolved:
        plan["pending_routes"] = sorted(unresolved)
    else:
        plan.pop("pending_routes")
        plan.pop("route_scores")
    if ready:
        plan["assignments"] = routed_assignments(plan)
    return set(ready)
