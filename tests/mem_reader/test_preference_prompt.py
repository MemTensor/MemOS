import pytest

from memos.templates.prefer_complete_prompt import (
    NAIVE_EXPLICIT_PREFERENCE_EXTRACT_PROMPT,
    NAIVE_EXPLICIT_PREFERENCE_EXTRACT_PROMPT_ZH,
    NAIVE_IMPLICIT_PREFERENCE_EXTRACT_PROMPT,
    NAIVE_IMPLICIT_PREFERENCE_EXTRACT_PROMPT_ZH,
)


def _prompt(kind, lang):
    return {
        ("explicit", "en"): NAIVE_EXPLICIT_PREFERENCE_EXTRACT_PROMPT,
        ("explicit", "zh"): NAIVE_EXPLICIT_PREFERENCE_EXTRACT_PROMPT_ZH,
        ("implicit", "en"): NAIVE_IMPLICIT_PREFERENCE_EXTRACT_PROMPT,
        ("implicit", "zh"): NAIVE_IMPLICIT_PREFERENCE_EXTRACT_PROMPT_ZH,
    }[kind, lang]


@pytest.mark.parametrize(
    ("prompt", "source_constraint", "scope_constraint"),
    [
        (
            NAIVE_EXPLICIT_PREFERENCE_EXTRACT_PROMPT,
            "even if it is wrapped in a user message",
            "rather than how many times it appears in the conversation",
        ),
        (
            NAIVE_EXPLICIT_PREFERENCE_EXTRACT_PROMPT_ZH,
            "即使这些内容被包装在 user 消息中",
            "而不是其在对话中出现的次数",
        ),
        (
            NAIVE_IMPLICIT_PREFERENCE_EXTRACT_PROMPT,
            "even if it is wrapped in a user message",
            "independent, consistent choices across turns",
        ),
        (
            NAIVE_IMPLICIT_PREFERENCE_EXTRACT_PROMPT_ZH,
            "即使这些内容被包装在 user 消息中",
            "跨轮、彼此独立且方向一致的用户选择",
        ),
    ],
)
def test_preference_prompts_include_source_and_scope_constraints(
    prompt: str,
    source_constraint: str,
    scope_constraint: str,
) -> None:
    assert source_constraint in prompt
    assert scope_constraint in prompt


@pytest.mark.parametrize(
    ("lang", "boundary", "evidence"),
    [("zh", "组织规定", "个人选择"), ("en", "organizational policies", "personal choice")],
)
def test_default_preferences_check_personal_scope_after_input(lang, boundary, evidence):
    for kind in ("explicit", "implicit"):
        prompt = _prompt(kind, lang)
        tail = prompt.split("{qa_pair}")[1]
        assert boundary in prompt and evidence in tail


@pytest.mark.parametrize(
    ("lang", "constraint"),
    [
        ("zh", "逐次选择"),
        ("en", "case-by-case choices"),
    ],
)
def test_explicit_default_excludes_inferred_patterns_at_output(lang, constraint):
    prompt = _prompt("explicit", lang)
    assert constraint in prompt.split("{qa_pair}")[1]
