"""Select historical targets for each incoming Decision before joint adjudication."""

from __future__ import annotations

import re

from .entry_checkpoint import active, memo, windows
from .judge import ModelError, ModelHub, log_model_issue, to_answers


MAX_TARGETS = 3
_SELECTION = {
    "none": "None of the historical candidates is affected.",
    "matched": "One or more historical candidates may be affected.",
    "overflow": "More than three historical targets are needed.",
    "incomplete": "A necessary target or evidence is missing.",
}
_RELATIONS = {
    "join": ("possible_join", "Confirm the same rule or an open objection without changing it"),
    "update": ("possible_update", "Explicitly revise a value or condition"),
    "replace": ("possible_replace", "Supersede an entire Decision"),
    "partial": ("possible_partial_replace", "Affect only part of the content or scope"),
    "conflict": (
        "possible_conflict",
        "Incompatible requirements without a clear revision or resolution",
    ),
    "resolve": ("possible_resolution", "Address an open objection"),
    "unclear": ("uncertain", "Plausible link with uncertain intent"),
}
_CLAUSE = re.compile(r"(?<=[。！？；，;])\s*|(?<=[.!?,])\s+|\n+")


class SelectionPendingError(ModelError):
    """A partial target set must not cause a partial commit."""


def inline_instructions() -> str:
    relations = "\n".join(f"{code}: {label}." for code, (_, label) in _RELATIONS.items())
    return f"""
For each new ID in history_candidates, first identify affected historical parents from
its own list only. Read objections as context. An objection ID or another new ID
cannot be a selection target. For an explicitly cited archived alias, select the owning
active parent, never its .h ID. For a same-batch revision use actions alone and
mark "none" for history when no old parent is affected. Use history_clauses for clause IDs. Match actor,
scope, object, action and condition. Mere topic overlap or applying a rule is not a match.
Compare history_topics with incoming topics, episode summary and the original quote.
Reject similar wording for unrelated deliverables, such as contracts versus software docs.
Check narrower overrides of a general rule. Include a selection object alongside actions.
For EVERY such new ID give "matched" or "none". For each match also add
"incomingID:parentID":"relation:clauseID" for the main affected clause. Omit unrelated pairs.
Use "none" for a rejected draft.
Example: "selection":{{"d1":"matched","d1:d0":"partial:d0.c1","d2":"none"}}.
Treat these matches as additions to history_matches for this same status response.
Limit matches to {MAX_TARGETS} distinct parents per new ID. Never truncate. If evidence
is missing or more are needed return only {{"needs_evidence":true}}.
{relations}
Compare the authors of existing and new decisions. Different members stating incompatible
values in the same scope means conflict unless the quote revises or settles the requirement.
"The limit is set to 8" after another member set 5 is conflict. "Raise the limit to 8" is
update. A final agreement on a disputed limit is resolve.
For each settled objection, read parent_decision_id. Select resolve on THAT parent
even if another active candidate already states the winning value. Use replace for
other displaced parents without objections. Before returning, check every existing
ID in scope, including duplicates. For a complete ruling, each displaced active
(status 0) and settled objection (status 2) needs its OWN archived action.
Selection alone never archives a row. Never omit an ID because its value won.
Example: d0 sets 5, d1 and d2 object with 8 and 7. After reviewing all positions,
the original speaker reports the team's final limit of 8 (d3). Return:
{{"actions":[
  {{"id":"d3","action":"active","target_id":null,"write_type":"overwrite","reason":"Final ruling."}},
  {{"id":"d0","action":"archived","target_id":"d3","reason":"Replaced."}},
  {{"id":"d1","action":"archived","target_id":"d3","reason":"Adopted."}},
  {{"id":"d2","action":"archived","target_id":"d3","reason":"Resolved."}}],
 "selection":{{"d3":"matched","d3:d0":"resolve:d0.c1"}},"partial_replacements":[]}}
If d3 merely supports d1, join d1 in actions and select its active parent d0:
{{"actions":[{{"id":"d3","action":"join","target_id":"d1"}}],
 "selection":{{"d3":"matched","d3:d0":"join:d0.c1"}},"partial_replacements":[]}}
If a supporter of d1 says "I withdraw 8 and personally support 5 now", use only:
{{"actions":[{{"id":"d3","action":"join","target_id":"d0"}}],
 "selection":{{"d3":"matched","d3:d0":"join:d0.c1"}},"partial_replacements":[]}}
The writer removes that member from d1. Omit d1 even if nobody else supports it.
"""


def expand_selection(payload: dict, questions: dict) -> dict:
    """Resolve omitted unrelated pairs in sparse LLM output. Selection results remain mandatory."""
    if "answers" in payload and len(payload) != 1:
        raise ModelError("dec.select unexpected fields outside the answer map")
    answers = payload.get("answers", payload)
    if not isinstance(answers, dict):
        raise ModelError("dec.select expects an answer map")
    values = {q: "none" for q in questions if ":" in q}
    for key, answer in answers.items():
        value = answer.get("choice") if isinstance(answer, dict) else answer
        if key not in questions or not isinstance(value, str):
            raise ModelError("dec.select invalid question or choice")
        values[key] = value
    return values


def _clauses(row: dict) -> dict[str, str]:
    pieces = [part.strip() for part in _CLAUSE.split(row["content"]) if part.strip()]
    return {f"{row['id']}.c{n}": part for n, part in enumerate(pieces, 1)}


def _evidence(row: dict) -> dict:
    fields = (
        "id",
        "subject",
        "author_name",
        "author_role",
        "chat_time",
        "topics",
        "episode_summary",
    )
    item = {key: row[key] for key in fields if row.get(key)}
    if row.get("quote") and row["quote"] != row["content"]:
        item["quote"] = row["quote"]
    return item


def _questions(state: dict) -> dict:
    def choice(question: str, criteria: dict) -> dict:
        return {"type": "choice", "question": question, "criteria": criteria}

    menus = {}
    for root, clauses in state["history"].items():
        menus[root] = {
            "none": "No plausible effect or only the same topic",
            **{
                f"{code}:{cid}": f"{description} ({cid})"
                for cid in clauses
                for code, (_, description) in _RELATIONS.items()
            },
        }
    questions = {}
    for row in state["incoming"]:
        key = row["id"]
        questions[key] = choice(f"Does {key} affect any of its historical candidates?", _SELECTION)
        for root in row["candidates"]:
            questions[f"{key}:{root}"] = choice(
                f"How might {key} affect {root} or its objections? Pick the main clause. "
                "Check history_topics against the incoming topics, episode_summary and original quote. "
                "Shared terms alone do not establish relevance across different deliverables. "
                "For cited_versions match the owning parent for that incoming ID only. "
                "Compare subject with history_subjects to distinguish different objects. "
                "Compare history_authors with author_name. Incompatible values from different "
                "members conflict unless the quote changes the requirement or settles it.",
                menus[root],
            )
    return questions


def _parse(state: dict, questions: dict, answers: dict) -> dict[str, list[dict]]:
    if not isinstance(answers, dict) or answers.keys() != questions.keys():
        raise ModelError("dec.select invalid answer keys")
    for key, question in questions.items():
        if (
            not isinstance(getattr(answers[key], "value", None), str)
            or answers[key].value not in question["criteria"]
        ):
            raise ModelError(f"dec.select missing or invalid answer for {key}")
        if answers[key].value == "incomplete":
            raise SelectionPendingError(f"dec.select incomplete for {key}")

    matches = {}
    for row in state["incoming"]:
        key = row["id"]
        targets = []
        for root in row["candidates"]:
            value = answers[f"{key}:{root}"].value
            if value == "none":
                continue
            code, clause = value.split(":")
            targets.append(
                {
                    "id": root,
                    "relation": _RELATIONS[code][0],
                    "clause": clause,
                    "clause_text": state["history"][root][clause],
                }
            )
        if answers[key].value == "overflow" or len(targets) > MAX_TARGETS:
            raise SelectionPendingError("dec.select overflow")
        elif (answers[key].value == "matched") != bool(targets):
            raise ModelError(f"dec.select inconsistent historical matches for {key}")
        elif targets:
            matches[key] = targets
    return matches


def inline_inputs(old: list[dict], matches: dict) -> dict:
    candidates = {
        key: [v["id"] for v in values if v.get("pending")] for key, values in matches.items()
    }
    candidates = {key: ids for key, ids in candidates.items() if ids}
    if not candidates:
        return {}
    roots = {key for ids in candidates.values() for key in ids}
    return {
        "history_candidates": candidates,
        "history_topics": {
            r["id"]: r["topics"] for r in old if r["id"] in roots and r.get("topics")
        },
        "history_clauses": {row["id"]: _clauses(row) for row in old if row["id"] in roots},
    }


def inline_matches(inputs: dict, selection: dict) -> dict:
    state = {
        "incoming": [
            {"id": k, "candidates": ids} for k, ids in inputs["history_candidates"].items()
        ],
        "history": inputs["history_clauses"],
    }
    questions = _questions(state)
    if not isinstance(selection, dict):
        raise ModelError("dec.select missing selection in dec.status")
    answers = expand_selection(selection, questions)
    return _parse(state, questions, to_answers(answers, questions))


def _action_targets(inputs: dict, actions: object) -> tuple[set[str], dict[str, set[str]]]:
    """Identify explicit edges independently of selection. No fuzzy ID repair."""
    drafts = {r["id"] for r in inputs["new_decisions"]}
    parents = {r["id"]: r for r in inputs["existing_decisions"] if r["status"] == 0}
    owners = {
        version["id"]: root for root, row in parents.items() for version in row.get("history", [])
    }
    rows = [a for a in actions if isinstance(a, dict)] if isinstance(actions, list) else []
    active = {a["id"] for a in rows if a.get("action") == "active" and isinstance(a.get("id"), str)}
    local, explicit = set(), {}
    for action in rows:
        key, target = action.get("id"), action.get("target_id")
        if not isinstance(key, str) or not isinstance(target, str):
            continue
        if action.get("action") == "archived" and target in active:
            if key in drafts and target in drafts:
                local.update((key, target))
            parent = owners.get(key, key)
            if parent in parents:
                explicit.setdefault(target, set()).add(parent)
    return local, explicit


def _report_bad_pairs(inputs: dict, answers: dict) -> None:
    """One event per kind, with the first zero-based position, never the model's ID."""
    new = {r["id"] for r in inputs["new_decisions"]}
    objections = {r["id"] for r in inputs["existing_decisions"] if r["status"] == 2}
    positions: dict[str, list[int]] = {}
    for index, key in enumerate(answers):
        if not isinstance(key, str) or ":" not in key:
            continue
        source, _, target = key.partition(":")
        if target in inputs["history_candidates"].get(source, ()):
            continue
        if target in new:
            category = "same_batch_target"
        elif target in objections:
            category = "objection_target"
        else:
            category = "unknown_target"
        positions.setdefault(category, []).append(index)
    for category, indexes in positions.items():
        log_model_issue(
            "dec.status",
            category,
            action="filter",
            field="selection",
            index=indexes[0],
            count=len(indexes),
        )


def _recover_pairs(inputs: dict, key: str, roots: list[str], answers: dict) -> list[dict]:
    """Validate independent pairs without discarding the relation or the clause."""
    recovered = []
    for root in roots:
        pair = f"{key}:{root}"
        if pair not in answers:
            continue
        query = {
            "history_candidates": {key: [root]},
            "history_clauses": {root: inputs["history_clauses"][root]},
        }
        try:
            matched = inline_matches(query, {key: "matched", pair: answers[pair]})
        except ModelError:
            continue
        recovered.extend(matched[key])
    return recovered if len(recovered) <= MAX_TARGETS else []


def status_matches(inputs: dict, selection: object, actions: object) -> tuple[dict, set[str]]:
    """Recover independent choices. Discarding a pair never grants a historical edge."""
    if isinstance(selection, dict):
        try:
            return inline_matches(inputs, selection), set()
        except ModelError:
            pass
    candidates = inputs["history_candidates"]
    raw = selection if isinstance(selection, dict) else {}
    if "answers" in raw:
        if not isinstance(raw["answers"], dict) or len(raw) != 1:
            # Mixed envelopes can contain contradictory answers. Treating
            # them as absent would let an action override a negative choice.
            return {}, set(candidates)
        raw = raw["answers"]
    _report_bad_pairs(inputs, raw)
    local, explicit = _action_targets(inputs, actions)
    matches, invalid = {}, set()
    for key, roots in candidates.items():
        choice = raw.get(key)
        if isinstance(choice, dict):
            choice = choice.get("choice")
        if choice in ("incomplete", "overflow"):
            invalid.add(key)
            continue
        allowed = {key, *(f"{key}:{root}" for root in roots)}
        answers = {k: raw[k] for k in allowed if k in raw}
        query = {**inputs, "history_candidates": {key: roots}}
        try:
            matched = inline_matches(query, answers)
        except SelectionPendingError:
            invalid.add(key)
            continue
        except ModelError:
            pass
        else:
            # A spurious pair alongside "none" is not proof that no parent
            # was affected. Do not let filtering promote a standalone create.
            if matched or not any(
                isinstance(k, str) and k.startswith(f"{key}:") and k not in allowed for k in raw
            ):
                matches.update(matched)
                continue
        if choice == "matched" and (recovered := _recover_pairs(inputs, key, roots, answers)):
            matches[key] = recovered
            continue
        # A direct edge can fill a missing pair only. Never replace an
        # explicit denial, a bad clause or a partial relation with it.
        direct = explicit.get(key, set())
        if (
            len(direct) == 1
            and direct.issubset(roots)
            and (key not in raw or choice == "matched")
            and not answers.keys() - {key}
        ):
            matches[key] = [{"id": next(iter(direct)), "direct": True}]
        elif key not in local:
            invalid.add(key)
    if invalid:
        log_model_issue(
            "dec.status", "invalid_choice", action="filter", field="selection", count=len(invalid)
        )
    return matches, invalid


def select_decisions(
    hub: ModelHub, old: list[dict], new: list[dict], candidates: dict[str, list[str]] | None = None
) -> tuple[list[dict], dict[str, list[dict]]]:
    """Return selected history with objections and the allowed targets for each new ID."""
    if not new:
        return [], {}
    history = {r["id"]: _clauses(r) for r in old if r["status"] == 0}
    # A reference may name a condition that the current rule no longer
    # contains. Include it only for its citing draft and eligible parent.
    citations: dict[str, dict[str, list[dict]]] = {}
    for parent in old:
        for alias in parent.get("history", ()):
            for key in alias.get("referenced_by", ()):
                citations.setdefault(key, {}).setdefault(parent["id"], []).append(
                    {**alias, "referenced_by": [key]}
                )
    incoming = []
    for row in new:
        roots = list(history) if candidates is None else candidates.get(row["id"])
        if roots is None or set(roots) - history.keys():
            raise ModelError("dec.select incomplete candidate map")
        if roots:
            draft = {**_evidence(row), "content": row["content"], "candidates": roots}
            cited = {k: v for k, v in citations.get(row["id"], {}).items() if k in roots}
            if cited:
                draft["cited_versions"] = cited
            incoming.append(draft)
    if not incoming:
        return [], {}

    def evidence(drafts: list[dict]) -> dict:
        roots = {k for row in drafts for k in row["candidates"]}
        return {
            "history": {k: v for k, v in history.items() if k in roots},
            "history_topics": {
                r["id"]: r["topics"] for r in old if r["id"] in roots and r.get("topics")
            },
            "history_subjects": {
                r["id"]: r["subject"] for r in old if r["id"] in roots and r.get("subject")
            },
            "history_authors": {
                r["id"]: r["author_name"] for r in old if r["id"] in roots and r.get("author_name")
            },
            "objections": [
                {
                    "parent": r["parent_decision_id"],
                    "content": r["content"],
                    **({"subject": r["subject"]} if r.get("subject") else {}),
                }
                for r in old
                if r["status"] == 2 and r["parent_decision_id"] in roots
            ],
            "incoming": drafts,
        }

    matches = {}
    for rows in windows(incoming) if active() else [incoming]:
        state = evidence(rows)

        def select(state=state):
            questions = _questions(state)
            return _parse(state, questions, hub.judge("dec.select", state, questions))

        try:
            matches.update(memo("dec.select", state, select))
        except ModelError:
            # Keep valid windows. Pending candidates are never accepted as matches or
            # memoized as a completed selection. The status response must resolve them.
            for row in rows:
                matches[row["id"]] = [{"id": root, "pending": True} for root in row["candidates"]]
    roots = {item["id"] for targets in matches.values() for item in targets}
    return [
        r
        for r in old
        if r["id"] in roots or (r["status"] == 2 and r["parent_decision_id"] in roots)
    ], matches
