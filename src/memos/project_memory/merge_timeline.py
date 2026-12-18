"""Timeline merge: a verified progress note is appended; timeline never edits or fences.

The same original statement extracted again under another draft id is one entry, so a retried
merge does not duplicate it. Entries are read and displayed in chat-time order.
"""

from __future__ import annotations

from memos.project_dbs.postgres_writer import stable_entry_id

from .add_algorithm import _terms
from .add_evidence import statement_key
from .merge_common import _extend, _timeline_sources


def _timeline_refs(row: dict) -> tuple:
    """The original SourceRefs that identify one timeline statement across drafts."""
    return tuple(
        sorted(
            (str(ref.get("message_id")), ref.get("source_path"), ref.get("start"), ref.get("end"))
            for ref in row.get("source_refs") or []
            if isinstance(ref, dict)
        )
    )


def prepare_timeline(
    topic: dict,
    episode: dict,
    draft: dict,
    touched: set[str] | None = None,
    *,
    decisions: list[dict],
) -> bool:
    """Only a Timeline draft can append progress. Never suppress an independent
    delivery just because its text contains a rule or shares a Decision's source."""
    text = statement_key(draft)
    if not text or any(statement_key(row) == text for row in decisions):
        return False
    refs = _timeline_refs(draft)
    previous = None
    for row in topic.get("timeline") or []:
        if row.get("derived_from"):
            continue
        if (
            refs
            and _timeline_refs(row) == refs
            and row.get("conversation_id") in (None, episode.get("conversation_id"))
        ):
            return False
        if row.get("episode_id") == episode["id"]:
            previous = row
    if previous and statement_key(previous) == text:
        return False
    item = {
        "id": stable_entry_id("timeline", f"{topic['id']}:{draft['draft_id']}"),
        "content": draft["content"],
        "episode_id": episode["id"],
        "conversation_id": episode.get("conversation_id"),
        "message_seq": draft.get("message_seq"),
        "time": draft["chat_time"],
        "user_ids": draft["authors"],
        "source_refs": draft["source_refs"],
        "sources": _timeline_sources(draft, episode),
    }
    topic["timeline"] = _extend(topic.get("timeline") or [], [item], "timeline")
    if touched is not None:
        touched.add(item["id"])
    return True


# Only a joint milestone can be replicated. Scores alone never authorize fan-out.
_SHARED_CONFIDENCE = 0.90


def timeline_candidates(assignments: list[dict]) -> dict[str, list[dict]]:
    """Index only Timeline drafts that would otherwise be copied to several Topics."""
    if len(assignments) < 2:
        return {}
    candidates: dict[str, list[dict]] = {}
    for group in assignments:
        for episode in group["episodes"]:
            for draft in episode.get("drafts", []):
                if draft.get("kind") == "timeline" and draft.get("draft_id"):
                    candidates.setdefault(draft["draft_id"], []).append(group["topic"])
    return {did: topics for did, topics in candidates.items() if len(topics) > 1}


def timeline_scores(rows: list[dict], matches: object) -> dict[str, tuple[float, str]]:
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


def timeline_routes(
    assignments: list[dict], scores: dict[str, dict[str, tuple[float, str]]]
) -> dict[str, list[str]]:
    """Keep one destination unless the best match and each extra have distinct evidence."""
    candidates = timeline_candidates(assignments)
    if not candidates:
        return {}
    drafts = {
        d["draft_id"]: d
        for group in assignments
        for ep in group["episodes"]
        for d in ep["drafts"]
        if d.get("draft_id") in candidates
    }
    routes = {}
    for did, topics in candidates.items():
        text = _terms(drafts[did].get("content") or "")
        ranked = []
        for topic in topics:
            tid = topic["id"]
            confidence, witness = scores.get(tid, {}).get(did, (0, ""))
            identity = _terms(
                " ".join(topic.get(k) or "" for k in ("topic_name", "deliverable", "topic_summary"))
            )
            # The source message may report several separate milestones. The object
            # must also be present in this note and identify this particular Topic.
            if witness and not (_terms(witness) & identity & text):
                confidence, witness = 0, ""
            if confidence < _SHARED_CONFIDENCE:
                witness = ""
            ranked.append((confidence, len(identity & text), tid, witness))
        # Stable ties prefer the original assignment order. Older plans have no scores.
        ranked.sort(key=lambda row: row[:2], reverse=True)
        _, _, primary, proof = ranked[0]
        routes[did] = [primary]
        if proof:
            used = [proof]
            for _, _, tid, witness in ranked[1:]:
                if witness and all(witness not in old and old not in witness for old in used):
                    routes[did].append(tid)
                    used.append(witness)
    return routes


def routed_assignments(plan: dict) -> list[dict]:
    """Project the S4 view without changing the complete drafts used for S3 validation."""
    groups = plan["assignments"]
    routes = plan.get("timeline_routes")
    if routes is None:
        routes = timeline_routes(groups, {})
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
                if d["kind"] != "timeline"
                or d["draft_id"] not in routes
                or tid in routes[d["draft_id"]]
            ]
            episodes.append({**ep, "drafts": drafts})
        result.append({**group, "episodes": episodes})
    return result
