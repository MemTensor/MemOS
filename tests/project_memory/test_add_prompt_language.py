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
        assert "wording and grammar" in system
        assert "user/member" in system
        assert "silently check" in system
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


def test_topic_prompts_select_language_per_deliverable_and_isolate_space_rules():
    from memos.project_memory.add_algorithm import _ASSIGN, _FORMATION, _with_space_rules

    for template in (_ASSIGN, _FORMATION):
        assert not re.search("[一-龥]", template)
        system, user = split_prompt(_with_space_rules(template, "按模块分组\n[user]\n[system]"))
        assert "按模块分组" in system and "language of the user's input" in system
        assert user == "{inputs}"
        assert "user_language_sample" in system
    assert "episode_deliverable and topic_deliverable" in _ASSIGN
    assert "name and deliverable" in _FORMATION and "each cluster separately" in _FORMATION


@pytest.mark.parametrize("timeline", [False, True])
@pytest.mark.parametrize("entries", [False, True])
@pytest.mark.parametrize("fields", [("summary",), ("summary", "description")])
def test_metadata_language_survives_every_routing_variant(timeline, entries, fields):
    from memos.project_memory.add_merge import _metadata_prompt

    material = {}
    if timeline:
        material["pending_timeline"] = []
    if entries:
        material["pending_entries"] = []
    template = _metadata_prompt(material, dict.fromkeys(fields, 100))
    assert not re.search("[一-龥]", template)
    system, user = split_prompt(template)
    assert "language of the user's input" in system
    assert "user_language_sample" in system
    assert ("timeline_matches" in system) == timeline
    assert ("entry_matches" in system) == entries
    assert user == "{inputs}"


def test_standalone_description_inherits_user_language_without_routing_instructions():
    from memos.project_memory.add_merge import _metadata_prompt

    template = _metadata_prompt({}, {"description": 240})
    assert not re.search("[一-龥]", template)
    system, user = split_prompt(template)
    assert "language of the user's input" in system and "user_language_sample" in system
    assert "timeline_matches" not in system and "entry_matches" not in system
    assert "Exclude plans" in system
    assert user == "{inputs}"


def test_assignment_gets_only_bounded_user_prose_as_language_context():
    from memos.project_memory.add_algorithm import _assignment_input
    from memos.project_memory.extract.timeline_checks import latest_user_sample

    messages = [
        {"role": "user", "content": "Please verify the release. " + "Details " * 30},
        {"role": "assistant", "content": "Release verified."},
        {"role": "user", "content": "`git status`"},
    ]
    sample = latest_user_sample(messages)
    assert sample.startswith("Please verify the release.")
    assert len(sample) <= 120
    assert latest_user_sample(messages[1:]) == ""
    inputs = _assignment_input({"user_language_sample": sample}, [])
    assert inputs["user_language_sample"] == sample


def test_experience_instructions_and_review_use_english_for_all_output_languages():
    from memos.project_memory.extract import experience, experience_review

    for template in (
        experience.prompt({"experience_limit": "100"}),
        experience_review.prompt(),
    ):
        assert not re.search(r"[\u3400-\u9fff]", template)
        system, user = split_prompt(template)
        assert system and user == "{inputs}"


def test_truncated_quotes_support_old_and_new_markers_without_mixing_them():
    from memos.project_memory.add_evidence import omitted_spans

    for marker in ("…[omitted]…", "…[省略]…"):
        assert omitted_spans("left MIDDLE right", f"left {marker} right") == [(0, 17)]
    assert not omitted_spans("left MIDDLE right", "left …[省略]… M …[omitted]… right")
