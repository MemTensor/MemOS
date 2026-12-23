"""PROJECT_MEMORY_ENTRY_TYPES: each entry type can be switched off for ablations."""

from __future__ import annotations

import pytest

from memos.project_memory import config
from memos.project_memory.add_extraction import extract_episode, extraction_prompt
from tests.project_memory.helpers import review_reply


ALL = frozenset({"decision", "experience", "timeline"})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, ALL),
        ("", ALL),
        ("  ", ALL),
        ("decision,experience,timeline", ALL),
        ("timeline", frozenset({"timeline"})),
        (" Decision , experience ", frozenset({"decision", "experience"})),
        ("experience,experience", frozenset({"experience"})),
    ],
)
def test_entry_types_parse_a_comma_list(raw, expected):
    assert config.parse_entry_types(raw) == expected


@pytest.mark.parametrize("raw", ["decisions", "decision,progress", ",", " , "])
def test_entry_types_reject_unknown_or_empty_lists(raw):
    with pytest.raises(ValueError, match="PROJECT_MEMORY_ENTRY_TYPES"):
        config.parse_entry_types(raw)


def test_entry_types_are_read_once_and_overridable(monkeypatch):
    assert config.enabled_entry_types() == config.ENTRY_TYPES
    monkeypatch.setattr(config, "ENTRY_TYPES", frozenset({"timeline"}))
    assert config.enabled_entry_types() == frozenset({"timeline"})
    assert config.enabled_entry_types(["decision"]) == frozenset({"decision"})
    with pytest.raises(ValueError):
        config.enabled_entry_types(["vote"])
    with pytest.raises(ValueError):
        config.enabled_entry_types([])


# ---------- extraction ----------
_DECISION_RULE = "Extract lasting project decisions"
_TIMELINE_RULE = "Record only significant state changes"
_EXPERIENCE_RULE = "从本窗口的 episode 中抽取有原文依据、可长期复用的 experience 草稿"
_RULES = {"decision": _DECISION_RULE, "timeline": _TIMELINE_RULE, "experience": _EXPERIENCE_RULE}


@pytest.mark.parametrize("disabled", sorted(ALL))
def test_the_prompt_only_asks_for_enabled_types(disabled):
    enabled = ALL - {disabled}
    prompt = extraction_prompt(enabled)
    for kind, rule in _RULES.items():
        assert (rule in prompt) == (kind in enabled)
    lines = prompt.splitlines()
    limits = [line for line in lines if line.startswith(("content 字数上限", "Content limit for"))]
    kinds = [line for line in lines if line.startswith(("kind 是", "kind is"))]
    if "decision" in enabled:
        assert '"kind":"decision"' in prompt and "Limit content to" in prompt
    shared = enabled - {"experience", "decision"}
    assert len(limits) == len(kinds) == len(shared)
    assert all(
        any(line.startswith((f"kind 是 {kind}", f"kind is {kind}")) for line in kinds)
        for kind in shared
    )
    assert ("content 最多" in prompt) == ("experience" in enabled)
    assert all(disabled not in line for line in limits + kinds)


def test_the_prompt_for_one_type_names_only_that_type():
    prompt = extraction_prompt({"timeline"})
    assert _TIMELINE_RULE in prompt
    assert _DECISION_RULE not in prompt and _EXPERIENCE_RULE not in prompt
    assert "card（" not in prompt  # experience card fields are not asked for


class Writer:
    def __init__(self, output):
        self.output = output
        self.calls = []
        self.prompts = []

    def write(self, scope, prompt, inputs):
        self.calls.append((scope, inputs))
        self.prompts.append(prompt)
        if scope == "episode.review.experience":
            return review_reply(inputs)
        if scope == "episode.summary":
            return {"episode_summary": self.output["episode_summary"]}
        kind = scope.rsplit(".", 1)[-1]
        return {"drafts": [d for d in self.output["drafts"] if d.get("kind") == kind]}


def _row(mid, role, content):
    return {
        "message_id": mid,
        "turn_id": "ask",
        "role": role,
        "content": content,
        "origin_task_id": "task",
        "origin_user_id": "member",
        "chat_time": "2026-11-19T09:00:00+08:00",
    }


_MESSAGES = [
    _row("ask", "user", "Keep the pool at 8 connections."),
    _row("reply", "assistant", "Set the pool to 8 connections after the timeout tests failed."),
    _row("run", "tool", "Timeout tests passed."),
]
_DRAFTS = {
    "decision": {
        "kind": "decision",
        "content": "Keep the pool at 8 connections.",
        "message_id": "ask",
        "quote": "Keep the pool at 8 connections.",
    },
    "timeline": {
        "kind": "timeline",
        "content": "Set the pool to 8 connections.",
        "message_id": "reply",
        "quote": "Set the pool to 8 connections",
    },
    "experience": {
        "admission_basis": "type:feedback｜feedback_id:ask｜action_id:reply｜success_id:run｜reason:Timeout tests passed",
        "kind": "experience",
        "content": "Pool size 8 after the timeout tests failed.",
        "message_id": "reply",
        "quote": "after the timeout tests failed",
        "card": {
            "task": "pool",
            "problem": "timeouts",
            "apply_steps": "use 8",
            "validation": "Timeout tests passed.",
            "signal": "test",
            "status": "verified",
        },
    },
}


@pytest.mark.parametrize("disabled", sorted(ALL))
def test_drafts_of_a_disabled_type_are_dropped_with_a_note(disabled):
    writer = Writer({"episode_summary": "Pool at 8 connections.", "drafts": list(_DRAFTS.values())})
    enabled = ALL - {disabled}
    result = extract_episode(writer, {"id": "ep"}, _MESSAGES, entry_types=enabled)
    assert len(writer.calls) == len(enabled) + 1 + int("experience" in enabled)
    assert any(scope == "episode.review.experience" for scope, _ in writer.calls) == (
        "experience" in enabled
    )
    assert all(_RULES[disabled] not in prompt for prompt in writer.prompts)
    assert sorted(d["kind"] for d in result["drafts"]) == sorted(enabled)
    assert all(n["reason"] != "kind_disabled" for n in result["draft_notes"])


def test_only_disabled_drafts_leave_the_episode_skipped():
    writer = Writer({"episode_summary": "Pool at 8.", "drafts": [_DRAFTS["decision"]]})
    result = extract_episode(writer, {"id": "ep"}, _MESSAGES, entry_types={"timeline"})
    assert len(writer.calls) == 2  # timeline, plus the summary
    assert result["drafts"] == [] and result["extract_status"] == "skipped"
    assert [n["reason"] for n in result["draft_notes"]] == []


def test_extraction_reads_the_configured_types(monkeypatch):
    monkeypatch.setattr(config, "ENTRY_TYPES", frozenset({"decision"}))
    writer = Writer({"episode_summary": "Pool at 8.", "drafts": list(_DRAFTS.values())})
    result = extract_episode(writer, {"id": "ep"}, _MESSAGES)
    assert [d["kind"] for d in result["drafts"]] == ["decision"]
    assert all(_TIMELINE_RULE not in prompt for prompt in writer.prompts)


# ---------- merge ----------
class MergeWriter:
    def __init__(self):
        self.calls = []

    def write(self, scope, *_args):
        self.calls.append(scope)
        if scope == "dec.status":
            from tests.project_memory.helpers import status_reply

            return status_reply(_args[-1])
        return (
            [{"action": "add", "target_id": None, "card": None, "reason": "new"}]
            if scope == "exp.merge"
            else {"results": []}
        )


def _merge_plan():
    from tests.project_memory.test_add_merge import plan_for

    plan = plan_for({"kind": "decision", "content": "池大小设为 16"})
    (episode,) = plan["assignments"][0]["episodes"]
    base = episode["drafts"][0]
    episode["drafts"] = [
        base,
        {**base, "draft_id": "progress", "kind": "timeline", "content": "已把池大小调为 16",
         "source_refs": [{"message_id": "progress-message", "source_path": "/content",
                          "start": 0, "end": 9}]},
        {**base, "draft_id": "lesson", "kind": "experience", "content": "池大小按压测结果定",
         "card": {"task": "调池大小", "problem": "超时", "apply_steps": "按压测定"}},
    ]  # fmt: skip
    plan["assignments"][0]["topic"]["experiences"] = [
        {"id": "known", "card": {"task": "旧", "problem": "旧", "apply_steps": "旧"}}
    ]
    return plan


@pytest.mark.parametrize("disabled", sorted(ALL))
def test_merge_skips_a_disabled_type(disabled):
    from tests.project_memory.helpers import plan_new_entries

    writer = MergeWriter()
    change = plan_new_entries(_merge_plan(), writer, entry_types=ALL - {disabled})
    proposed = change["topics"][0]["topic"]
    contents = {
        "decision": [
            d["content"] for d in change.get("decision_batch", {}).get("rows", {}).values()
        ],
        "timeline": [t["content"] for t in proposed["timeline"]],
        "experience": [e["card"]["apply_steps"] for e in proposed["experiences"]],
    }
    assert contents["decision"] == ([] if disabled == "decision" else ["池大小设为 16"])
    expected_timeline = []
    if disabled != "timeline":
        expected_timeline.append("已把池大小调为 16")
    assert contents["timeline"] == expected_timeline
    assert contents["experience"] == (["旧"] if disabled == "experience" else ["旧", "按压测定"])
    assert ("exp.merge" in writer.calls) == (disabled != "experience")


# ---------- Formation ----------
def _episode(*kinds, turns=1):
    return {
        "id": "one",
        "turn_count": turns,
        "drafts": [
            {"kind": kind, "origin": "member", "episode_id": "one",
             "source": {"turn_ids": ["turn-one"], "message_ids": [f"m{n}"]}}
            for n, kind in enumerate(kinds)
        ],
    }  # fmt: skip


def test_formation_counts_only_enabled_types():
    from memos.project_memory.add_algorithm import _has_evidence

    decided = [_episode("decision")]
    assert _has_evidence(decided, entry_types=ALL)
    assert not _has_evidence(decided, entry_types={"experience", "timeline"})
    progress = [_episode("decision", "timeline", turns=2)]
    assert _has_evidence(progress, entry_types={"timeline", "experience"}) is False
    assert _has_evidence([_episode("timeline", "timeline", turns=2)], entry_types={"timeline"})


def test_formation_archives_episodes_without_an_enabled_decision_or_experience(monkeypatch):
    from datetime import datetime, timezone

    from memos.project_memory.add_algorithm import organize_staged

    now = datetime(2026, 11, 20, tzinfo=timezone.utc)
    staged = {**_episode("decision"), "space_id": "space", "episode_summary": "pool",
              "staged_at": now, "staged_attempts": 2}  # fmt: skip

    class NoClusters:
        def write(self, scope, *_args):
            return {
                "clusters": [],
                "remain_staged": [{"episode_id": staged["id"], "reason": "ambiguous"}],
            }

    def status(types):
        monkeypatch.setattr(config, "ENTRY_TYPES", frozenset(types))
        plan = organize_staged(NoClusters(), [staged], {"id": "space"}, [], now=now)
        return plan["staged_updates"][0]["status"]

    assert status(ALL) == "long_unassigned"
    assert status({"timeline", "experience"}) == "archived"


# ---------- Topic summary ----------
class MetadataWriter:
    def __init__(self):
        self.inputs = []

    def write(self, scope, prompt, inputs=None):
        self.inputs.append(inputs)
        return {
            "summary": "连接池",
            "description": "当前做法：调整连接池。\n\n当前进展：连接池大小",
        }


@pytest.mark.parametrize("disabled", sorted(ALL))
def test_summary_input_uses_only_enabled_types(disabled):
    from memos.project_memory.add_merge import topic_metadata

    topic = {
        "id": "topic",
        "topic_name": "连接池",
        "decisions": [{"content": "决策甲", "time": "2026-11-01T00:00:00Z"}],
        "experiences": [{"card": {"apply_steps": "经验乙"}}],
        "timeline": [{"content": "进展丙", "time": "2026-11-02T00:00:00Z"}],
    }
    episodes = [
        {"id": "ep", "episode_summary": "摘要",
         "drafts": [{"kind": "decision", "content": "草稿决策"},
                    {"kind": "experience", "content": "草稿经验"},
                    {"kind": "timeline", "content": "草稿进展"}]}
    ]  # fmt: skip
    writer = MetadataWriter()
    topic_metadata(writer, topic, episodes, entry_types=ALL - {disabled})
    (inputs,) = writer.inputs
    facts = "\n".join(
        [
            *inputs["episode_summaries"],
            *(text for group in inputs["evidence"].values() for text in group),
        ]
    )
    words = {"decision": ("决策甲", "草稿决策"), "experience": ("经验乙", "草稿经验"),
             "timeline": ("进展丙", "草稿进展")}  # fmt: skip
    for kind, (current, drafted) in words.items():
        assert (current in facts) == (kind != disabled)
        assert (drafted in facts) == (kind != disabled)
    assert "摘要" in facts
