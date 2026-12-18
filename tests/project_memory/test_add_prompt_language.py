"""Check the instructions that reach the Add models, independently of input language."""

import re

import pytest

from memos.project_memory.add_vectors import _TURN_SUMMARY_PROMPT
from memos.project_memory.extract import gates, summary
from memos.project_memory.judge import fill, split_prompt
from memos.project_memory.prompts import JUDGE_LLM


@pytest.mark.parametrize(
    ("template", "placeholder", "fields"),
    [
        (_TURN_SUMMARY_PROMPT, "{turn}", ("turn_summary",)),
        (summary.prompt({"summary_limit": "123"}), "{inputs}", ("episode_summary", "carry", "123")),
    ],
    ids=["turn", "episode"],
)
def test_summary_language_is_explicit_in_system_message(template, placeholder, fields):
    assert not re.search("[一-龥]", template)
    for data in ("Please check the export.", "请检查导出。"):
        system, user = split_prompt(fill(template, {placeholder: data}))
        assert "language of the user's input" in system
        assert all(field in system for field in fields)
        assert user == data


def test_judge_instructions_are_english_and_keep_fixed_answers():
    assert not re.search("[一-龥]", JUDGE_LLM + gates.CHATTER_QUESTION)
    system, user = split_prompt(JUDGE_LLM)
    assert all(token in system for token in ("noul", "yes", "no", "unsure", "choice", "criteria"))
    assert "{state}" in user and "{questions}" in user


def test_timeline_and_repair_share_language_and_evidence_requirements():
    from memos.project_memory.extract import timeline
    from memos.project_memory.extract.repair import repair_draft

    class Capture:
        def write(self, scope, prompt, inputs):
            assert scope == "draft.repair"
            self.prompt = prompt
            return {}

    hub = Capture()
    repair_draft(hub, {"kind": "timeline"}, "quote_not_found")
    for template in (timeline.prompt({"timeline_limit": "90"}), hub.prompt):
        assert not re.search("[一-龥]", template)
        system, user = split_prompt(template)
        assert user == "{inputs}"
        assert "language of the user's input" in system
        assert "timeline_conditional_rule" in system
        assert "Never translate quote" in system
