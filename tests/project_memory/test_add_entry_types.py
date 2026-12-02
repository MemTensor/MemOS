"""PROJECT_MEMORY_ENTRY_TYPES: each entry type can be switched off for ablations."""

from __future__ import annotations

import pytest

from memos.project_memory import config
from memos.project_memory.add_extraction import extract_episode, extraction_prompt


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
_DECISION_RULE = "decision 只记范围内的规则"
_TIMELINE_RULE = "timeline 记 Agent 在这一段里明确报告的可验证结果"
_EXPERIENCE_RULE = "experience 记排查或试错后得到的、可复用的做法"
_RULES = {"decision": _DECISION_RULE, "timeline": _TIMELINE_RULE, "experience": _EXPERIENCE_RULE}


@pytest.mark.parametrize("disabled", sorted(ALL))
def test_the_prompt_only_asks_for_enabled_types(disabled):
    enabled = ALL - {disabled}
    prompt = extraction_prompt(enabled)
    for kind, rule in _RULES.items():
        assert (rule in prompt) == (kind in enabled)
    limits = next(line for line in prompt.splitlines() if line.startswith("content 字数上限"))
    kinds = next(line for line in prompt.splitlines() if line.startswith("kind 是"))
    assert disabled not in limits and disabled not in kinds
    assert all(kind in kinds for kind in enabled)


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
        return self.output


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
        "kind": "experience",
        "content": "Pool size 8 after the timeout tests failed.",
        "message_id": "reply",
        "quote": "after the timeout tests failed",
        "card": {"task_intent": "pool", "problem": "timeouts", "principle": "use 8"},
    },
}


@pytest.mark.parametrize("disabled", sorted(ALL))
def test_drafts_of_a_disabled_type_are_dropped_with_a_note(disabled):
    writer = Writer({"episode_summary": "Pool at 8 connections.", "drafts": list(_DRAFTS.values())})
    enabled = ALL - {disabled}
    result = extract_episode(writer, {"id": "ep"}, _MESSAGES, entry_types=enabled)
    assert len(writer.calls) == 1  # a disabled type is no reason to ask again
    assert _RULES[disabled] not in writer.prompts[0]
    assert sorted(d["kind"] for d in result["drafts"]) == sorted(enabled)
    (note,) = [n for n in result["draft_notes"] if n["reason"] == "kind_disabled"]
    assert note["kind"] == disabled


def test_only_disabled_drafts_leave_the_episode_skipped():
    writer = Writer({"episode_summary": "Pool at 8.", "drafts": [_DRAFTS["decision"]]})
    result = extract_episode(writer, {"id": "ep"}, _MESSAGES, entry_types={"timeline"})
    assert len(writer.calls) == 1
    assert result["drafts"] == [] and result["extract_status"] == "skipped"
    assert [n["reason"] for n in result["draft_notes"]] == ["kind_disabled"]


def test_extraction_reads_the_configured_types(monkeypatch):
    monkeypatch.setattr(config, "ENTRY_TYPES", frozenset({"decision"}))
    writer = Writer({"episode_summary": "Pool at 8.", "drafts": list(_DRAFTS.values())})
    result = extract_episode(writer, {"id": "ep"}, _MESSAGES)
    assert [d["kind"] for d in result["drafts"]] == ["decision"]
    assert _TIMELINE_RULE not in writer.prompts[0]
