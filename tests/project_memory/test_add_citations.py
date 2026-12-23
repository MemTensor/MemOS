"""Decision and experience citations: observation ids picked from the Episode's anchors."""

from __future__ import annotations

import json

from datetime import datetime, timezone
from types import SimpleNamespace

from memos.project_memory.add_evidence import collect_anchors
from memos.project_memory.add_extraction import extract_episode, extraction_prompt
from tests.project_memory.helpers import plan_new_entries


def _row(mid, role, content="", calls=None):
    return {
        "message_id": mid,
        "turn_id": "ask",
        "role": role,
        "content": content,
        "tool_calls": calls,
        "origin_task_id": "task",
        "origin_user_id": "member",
        "conversation_key": "chat",
        "chat_time": "2026-11-19T09:00:00+08:00",
    }


def _edit(path):
    arguments = json.dumps({"file_path": path, "new_string": "POOL = 8"})
    return {"id": path, "function": {"name": "Edit", "arguments": arguments}}


MESSAGES = [
    _row("ask", "user", "Keep the pool at 8 in src/pool.py."),
    _row("edit", "assistant", "Set POOL = 8.", [_edit("src/pool.py"), _edit("src/db.py")]),
    {**_row("pool-ok", "tool", "success"), "tool_call_id": "src/pool.py"},
    {**_row("db-ok", "tool", "success"), "tool_call_id": "src/db.py"},
]


class Writer:
    def __init__(self, drafts):
        self.output = {"episode_summary": "Pool kept at 8.", "drafts": drafts}
        self.inputs = []

    def write(self, scope, prompt, inputs):
        self.inputs.append(inputs)
        if scope == "episode.review.experience":
            from tests.project_memory.helpers import review_reply

            return review_reply(inputs)
        return self.output


def _anchors_input():
    writer = Writer([])
    extract_episode(writer, {"id": "ep"}, MESSAGES)
    return writer.inputs[0]["anchors"]


def test_the_model_sees_one_alias_per_anchor_key_preferring_the_strong_observation():
    rows = _anchors_input()
    assert [(row["id"], row["path"], row["strength"]) for row in rows] == [
        ("a1", "src/pool.py", "strong"),
        ("a2", "src/db.py", "strong"),
    ]
    assert rows[0]["message_id"] == "edit"
    assert "citations" in extraction_prompt() and "anchors" in extraction_prompt()


def test_no_anchor_input_or_rule_when_only_timeline_is_extracted():
    writer = Writer([])
    extract_episode(writer, {"id": "ep"}, MESSAGES, entry_types={"timeline"})
    assert "anchors" not in writer.inputs[0]
    assert "citations" not in extraction_prompt({"timeline"})


def _decision(**extra):
    return {
        "kind": "decision",
        "content": "Keep the pool at 8.",
        "message_id": "ask",
        "quote": "Keep the pool at 8 in src/pool.py.",
        **extra,
    }


def test_citations_map_to_observation_ids_and_unknown_ones_are_noted():
    anchors = collect_anchors(MESSAGES)
    strong = {a["path"]: a["observation_id"] for a in anchors if a["strength"] == "strong"}
    mention = next(a["observation_id"] for a in anchors if a["strength"] == "weak")
    drafts = [
        _decision(citations=["a1", "a9", mention, "a1", 3]),
        {"kind": "timeline", "content": "Set POOL = 8.", "message_id": "edit",
         "quote": "Set POOL = 8.", "citations": ["a2"]},
    ]  # fmt: skip
    result = extract_episode(Writer(drafts), {"id": "ep"}, MESSAGES)
    by_kind = {draft["kind"]: draft for draft in result["drafts"]}
    assert by_kind["decision"]["citations"] == [strong["src/pool.py"], mention]
    assert "citations" not in by_kind["timeline"]
    (note,) = [n for n in result["draft_notes"] if n["reason"] == "unknown_citation"]
    assert note["unknown"] == ["a9", "3"]


def test_an_experience_cites_too_and_no_citations_is_an_empty_list():
    experience = {"kind": "experience", "content": "Pool 8 after timeouts.",
                  "admission_basis": "type:feedback｜feedback_id:ask｜action_id:edit｜success_id:run｜reason:Pool tests passed",
                  "message_id": "edit", "quote": "Set POOL = 8.", "citations": ["a2"],
                  "card": {"task": "pool", "problem": "timeouts", "apply_steps": "Set POOL = 8.",
                           "validation": "Pool tests passed.", "signal": "test", "status": "verified"}}  # fmt: skip
    messages = [*MESSAGES, _row("run", "tool", "Pool tests passed.")]
    result = extract_episode(Writer([experience, _decision()]), {"id": "ep"}, messages)
    by_kind = {draft["kind"]: draft for draft in result["drafts"]}
    db = next(a for a in collect_anchors(MESSAGES) if a["path"] == "src/db.py")
    assert by_kind["experience"]["citations"] == [db["observation_id"]]
    assert by_kind["decision"]["citations"] == []


# ---------- merge and storage ----------
class MergeWriter:
    def __init__(self, experience=None):
        self.experience = experience or [
            {"action": "add", "target_id": None, "card": None, "reason": "new"}
        ]

    def write(self, scope, *args):
        return self.experience

    def judge(self, scope, _state, questions):
        value = "yes"
        return {key: SimpleNamespace(value=value) for key in questions}


def _plan(drafts, topic=None):
    from tests.project_memory.test_add_merge import plan_for

    plan = plan_for({}, topic)
    base = plan["assignments"][0]["episodes"][0]["drafts"][0]
    plan["assignments"][0]["episodes"][0]["drafts"] = [{**base, **d} for d in drafts]
    return plan


def _topic(**entries):
    return {"id": "topic", "space_id": "space", "version": 1, "topic_name": "Pools",
            "topic_summary": "", "topic_description": "", "decisions": [], "experiences": [],
            "timeline": [], **entries}  # fmt: skip


def test_a_new_decision_keeps_its_citations():
    plan = _plan([{"kind": "decision", "content": "Pool 8", "citations": ["o1"]}])
    (decision,) = plan_new_entries(plan)["decision_batch"]["rows"].values()
    assert decision["extra"]["citations"] == ["o1"]


def test_reaffirming_keeps_both_statements_citations():
    from memos.project_memory.decision_join import _combine

    def decision(eid, citations):
        plan = _plan([{"kind": "decision", "content": "Pool 8", "citations": citations}])
        plan["assignments"][0]["episodes"][0]["id"] = eid
        (row,) = plan_new_entries(plan)["decision_batch"]["rows"].values()
        return row

    old = decision("first", ["o-old"])
    new = decision("second", ["o-new", "o-old"])
    assert _combine(old, [new])["extra"]["citations"] == ["o-old", "o-new"]
    assert old["extra"]["citations"] == ["o-old"]


def test_experiences_keep_and_union_their_citations():
    from memos.project_memory.add_merge import prepare_merge

    card = {"task": "pool", "problem": "timeouts", "apply_steps": "use 8"}
    draft = {"kind": "experience", "content": "use 8", "card": card, "citations": ["o-new"]}
    (added,) = prepare_merge(None, _plan([draft]))["topics"][0]["topic"]["experiences"]
    assert added["citations"] == ["o-new"]

    stored = {"id": "e1", "card": card, "exp_status": "candidate", "confidence": 0.5,
              "time": "2026-11-19T00:00:00Z", "user_ids": ["user"], "sources": [],
              "history": [], "citations": ["o-old"]}  # fmt: skip
    confirm = MergeWriter(
        experience=[{"action": "confirm", "target_id": "e1", "card": None, "reason": "evidence"}]
    )
    plan = _plan([draft], _topic(experiences=[stored]))
    (confirmed,) = prepare_merge(confirm, plan)["topics"][0]["topic"]["experiences"]
    assert confirmed["citations"] == ["o-old", "o-new"]


def test_entries_store_the_anchor_keys_behind_their_citations():
    from memos.project_memory.add_merge import prepare_merge

    anchors = [
        {"observation_id": "o1", "binding_id": "b", "key": "anchor:pools:pool"},
        {"observation_id": "o2", "binding_id": "b", "key": "path:b:src/db.py"},
    ]
    plan = _plan(
        [{"kind": "decision", "content": "Pool 8", "citations": ["o1"]}],
        _topic(anchors=anchors),
    )
    (decision,) = plan_new_entries(plan)["decision_batch"]["rows"].values()
    assert decision["extra"]["anchor_keys"] == ["anchor:pools:pool"]

    card = {"task": "pool", "problem": "timeouts", "apply_steps": "use 8"}
    draft = {"kind": "experience", "content": "use 8", "card": card, "citations": ["o2"]}
    plan = _plan([draft], _topic(anchors=anchors))
    (added,) = prepare_merge(None, plan)["topics"][0]["topic"]["experiences"]
    assert added["anchor_keys"] == ["path:b:src/db.py"]


def test_committed_entries_store_citations_in_extra():
    from memos.project_memory.add_layout import entry_item, entry_model

    at = datetime(2026, 11, 19, tzinfo=timezone.utc)
    decision = entry_model(
        "decision",
        {
            "id": "d1",
            "content": "Pool 8",
            "time": "2026-11-19T00:00:00Z",
            "user_ids": ["user"],
            "source": {"message_id": "old", "quote": "Pool 8"},
            "citations": ["o-old"],
        },
        at,
    )
    assert decision.extra.citations == ["o-old"]
    experience = entry_model(
        "experience",
        {"id": "e1", "card": {"task": "a", "problem": "b", "apply_steps": "c"},
         "time": "2026-11-19T00:00:00Z", "citations": ["o1"]},
        at,
    )  # fmt: skip
    assert experience.extra.citations == ["o1"]
    assert entry_item(decision)["citations"] == ["o-old"]
    assert entry_item(experience)["citations"] == ["o1"]


def test_experience_display_anchors_use_cited_paths_and_keep_all_search_keys():
    from memos.project_memory.add_merge import prepare_merge

    anchors = [
        {"observation_id": f"o{i}", "path": f"src/{i}.py", "key": f"path:b:src/{i}.py"}
        for i in range(7)
    ]
    card = {"task": "pool", "problem": "timeouts", "apply_steps": "use 8"}
    draft = {
        "kind": "experience",
        "content": "use 8",
        "card": card,
        "citations": [f"o{i}" for i in range(1, 7)],
    }
    stored = {
        "id": "e1",
        "card": {**card, "anchors": ["src/2.py", "original.py"]},
        "confidence": 0.5,
        "time": "2026-11-19T00:00:00Z",
        "user_ids": ["user"],
    }
    plan = _plan([draft], _topic(anchors=anchors, experiences=[stored]))
    hub = MergeWriter(
        experience=[{"action": "confirm", "target_id": "e1", "card": None, "reason": "ok"}]
    )
    (saved,) = prepare_merge(hub, plan)["topics"][0]["topic"]["experiences"]
    assert saved["card"]["anchors"] == [
        "src/2.py",
        "original.py",
        "src/1.py",
        "src/3.py",
        "src/4.py",
    ]
    assert saved["anchor_keys"] == [a["key"] for a in anchors[1:]]
