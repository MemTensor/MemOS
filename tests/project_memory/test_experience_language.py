"""Language selection for the two experience writers, independent of quoted evidence."""

import json

from unittest.mock import patch

import pytest

from memos.project_memory import prompts
from memos.project_memory.add_limits import LIMITS
from memos.project_memory.add_merge import prepare_merge
from memos.project_memory.extract import experience, summary
from memos.project_memory.extract.episode import extract_episode
from memos.project_memory.judge import split_prompt
from memos.project_memory.merge_experience import _merge_replies
from memos.project_memory.types import ExperienceCard
from tests.project_memory.test_add_extraction import Writer, row
from tests.project_memory.test_add_merge import _experience_plan


def _extraction_prompts(hub):
    return [
        prompt
        for (scope, _), prompt in zip(hub.calls, hub.prompts, strict=True)
        if scope == experience.SCOPE
    ]


@pytest.mark.parametrize(
    ("role", "body", "expected"),
    [
        ("user", "Please fix the export.", "Please fix the export."),
        (
            "member",
            "请修复导出\nTypeError: cannot read properties of undefined\n"
            "  at exportOrders (/srv/service/export.js:12)\n[ERROR] failed to export orders\n"
            "src/services/export_orders.py export_orders_by_date",
            "请修复导出",
        ),
        ("user", "~~~python\nprint('hello')\n~~~\nhttps://example.org", "上次请检查导出。"),
        ("user", "请检查 `load_all_orders` 的问题", "请检查   的问题"),
        ("user", "请修复：ValueError: expected exactly one matching row", "请修复："),
        ("user", "pytest -q", "上次请检查导出。"),
        ("agent", "All checks passed.", "上次请检查导出。"),
        ("user", "出力を確認してください。", "出力を確認してください。"),
    ],
)
def test_extraction_uses_user_prose_without_classifying_language(role, body, expected):
    noise = "大量无关的中文材料 unrelated English text " * 100
    messages = [
        row("s", "system", noise),
        row("m", role, body, attachments=[{"status": "done", "text": noise}]),
        row("a", "agent", noise, tool_calls=[{"function": {"name": noise}}]),
        row("t", "tool", noise),
    ]
    hub = Writer({"drafts": [], "episode_summary": ""})
    with patch("memos.mem_reader.read_multi_modal.detect_lang") as detect:
        extract_episode(
            hub,
            {"previous": {"episode_summary": noise}},
            messages,
            [row("p", "user", "上次请检查导出。")],
            entry_types={"experience"},
        )
    detect.assert_not_called()
    (prompt,) = _extraction_prompts(hub)
    assert prompt == experience.prompt({"experience_limit": str(LIMITS.experience)})
    (inputs,) = hub.inputs(experience.SCOPE)
    assert inputs["user_language_sample"] == expected
    assert inputs["episode"][0]["content"] == body
    assert "user_language_sample" not in hub.inputs(summary.SCOPE)[0]


def test_no_query_uses_saved_sample_unless_previous_episode_is_newer():
    prior = {"user_language_sample": "请检查导出。"}
    messages = [row("a", "agent", "Export failed.")]
    hub = Writer({"drafts": [], "episode_summary": ""})
    for previous in (prior, {**prior, "first_chat_time": "2026-12-30T10:00:00Z"}):
        extract_episode(hub, {"previous": previous}, messages, entry_types={"experience"})
    saved, backfill = hub.inputs(experience.SCOPE)
    assert saved["user_language_sample"] == prior["user_language_sample"]
    assert not backfill.get("user_language_sample")
    assert len(set(_extraction_prompts(hub))) == 1


def test_same_prompt_across_languages_windows_and_retries():
    messages = [
        row("q", "user", "请检查导出。", turn_id="1"),
        row("a", "agent", "Run the checks. " * 40, turn_id="2"),
        row("q2", "user", "Now fix the build.", turn_id="3"),
    ]
    hub = Writer({"episode_summary": ""}, {"episode_summary": "", "drafts": []})
    result = extract_episode(hub, {}, messages, input_budget=300, entry_types={"experience"})
    calls = _extraction_prompts(hub)
    assert len(calls) > result["windows_done"] > 1
    assert len(set(calls)) == 1
    samples = [item["user_language_sample"] for item in hub.inputs(experience.SCOPE)]
    assert samples[:-1] == ["请检查导出。"] * (len(samples) - 1)
    assert samples[-1] == "Now fix the build."


def test_experience_template_contract():
    prompt = experience.prompt({"experience_limit": "123"})
    system, user = split_prompt(prompt)
    assert user == "{inputs}"
    assert "123" in system and "{experience_limit}" not in system
    start = system.index('{"drafts": [{')
    example, _ = json.JSONDecoder().raw_decode(system[start:])
    draft = example["drafts"][0]
    assert draft["card"]["validation"] in draft["quote"]
    assert draft["card"]["signal"] == "test" and draft["card"]["status"] == "verified"
    assert "…[omitted]…" in system
    assert prompts.OUTPUT_LANGUAGE.strip() in system
    assert "user_language_sample" in system and "Never translate quote" in system
    assert "in English" not in system and "用中文" not in system


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_merge_reuses_one_system_prompt_for_all_languages_batches_and_retry(lang):
    body = "修复导出时内存耗尽" if lang == "zh" else "Fix export memory usage"
    evidence = ("passed the entire export test" if lang == "zh" else "导出测试通过") * 50
    card = ExperienceCard(task=body, validation=evidence)
    old = [ExperienceCard(id=str(i), task=body if i == 0 else evidence) for i in range(11)]
    calls = []
    retries = iter([True, False])

    class Hub:
        def write(self, scope, prompt, inputs, placeholders):
            assert json.loads(placeholders["{{new_card}}"])["validation"] == evidence
            calls.append(prompt)
            if len(json.loads(placeholders["{{candidates}}"])) == 1 and next(retries):
                return []
            return [{"action": "add", "target_id": None, "card": None, "reason": "independent"}]

    with patch("memos.mem_reader.read_multi_modal.detect_lang") as detect:
        assert _merge_replies(Hub(), card, []) == [{"action": "add"}]
        detect.assert_not_called()
        _merge_replies(Hub(), card, old)
    detect.assert_not_called()
    assert len(calls) == 3
    assert set(calls) == {prompts.EXP_MERGE}
    system, user = split_prompt(calls[0])
    assert calls[0].startswith(prompts.EXPERIENCE_LANGUAGE)
    assert experience.prompt({}).startswith(prompts.EXPERIENCE_LANGUAGE)
    assert "new_card.user_language_sample" in system
    assert "each target card" in system and "same Topic" in system
    assert "in English" not in system and "用中文" not in system
    for key in ("{{new_card}}", "{{candidates}}"):
        assert key not in system and user.count(key) == 1


@pytest.mark.parametrize("sample", ["Please check the export.", "请检查导出。", ""])
def test_merge_gets_the_episode_sample_and_existing_topic_context_without_changing_evidence(sample):
    plan = _experience_plan()
    assignment = plan["assignments"][0]
    assignment["episodes"][0]["user_language_sample"] = sample
    assignment["topic"]["timeline"] = [{"content": "连接池上限调整完成。"}]
    calls = []

    class Hub:
        def write(self, scope, prompt, inputs, placeholders):
            assert scope == "exp.merge"
            calls.append(json.loads(placeholders["{{new_card}}"]))
            return [{"action": "add", "target_id": None, "card": None, "reason": "independent"}]

    result = prepare_merge(Hub(), plan)
    (new,) = calls
    assert new.get("user_language_sample", "") == sample
    assert new["topics"][0]["timeline"] == ["连接池上限调整完成。"]
    assert new["source_excerpt"] == "先查连接池上限"
    assert "user_language_sample" not in result["topics"][0]["topic"]["experiences"][-1]["card"]


def test_no_language_detection_for_other_memory_types():
    hub = Writer({"episode_summary": "", "drafts": []})
    with patch("memos.mem_reader.read_multi_modal.detect_lang") as detect:
        extract_episode(
            hub, {}, [row("m", "user", "Check the export.")], entry_types={"timeline", "decision"}
        )
    detect.assert_not_called()


def test_project_facts_and_member_corrections_are_experience_only():
    prompt = experience.prompt({"experience_limit": "123"})
    assert "project knowledge" in prompt and "human feedback" in prompt
    assert "new_card.quote" in prompts.EXP_MERGE and "dependencies" in prompts.EXP_MERGE


@pytest.mark.parametrize("quote", ["检查路由表。", "不存在的方案。"])
def test_adoption_uses_the_original_proposal_across_windows(quote):
    messages = [
        row("m1", "user", "请定位接口。", turn_id="a"),
        row("m2", "tool", "x" * 280, turn_id="a"),
        row("m3", "assistant", "第一种，检查路由表。第二种，查看配置文件。", turn_id="a"),
        row("m4", "user", "按第一个办。", turn_id="b"),
        row("m5", "assistant", "收到。" + "y" * 240, turn_id="b"),
    ]
    carry = "第一种 assistant id=m3 检查路由表。第二种 assistant id=m3 查看配置文件。"
    draft = {
        "kind": "experience",
        "origin": "adopted",
        "message_id": "m4",
        "quote": "按第一个办。",
        "context": [{"message_id": "m3", "quote": quote}],
        "content": "检查路由表。",
        "card": {"task": "定位接口", "problem": "查找入口", "apply_steps": "1. 检查路由表。"},
    }
    hub = Writer(
        {"episode_summary": "定位接口。", "carry": carry, "drafts": []},
        {"episode_summary": "定位接口。", "drafts": [draft]},
    )
    result = extract_episode(
        hub, {"id": "ep"}, messages, input_budget=300, entry_types={"experience"}
    )
    assert result["windows_done"] == 2
    carry_prompt = " ".join(summary.prompt({}).split())
    assert "short, contiguous verbatim quote" in carry_prompt
    assert "original message ID" in carry_prompt
    assert "original message ID" in _extraction_prompts(hub)[1]
    second = hub.inputs(experience.SCOPE)[1]
    assert second["window"]["carry"] == carry
    assert "m3" not in {msg["id"] for msg in second["episode"]}
    if quote == "检查路由表。":
        assert result["drafts"][0]["context_refs"][0]["message_id"] == "m3"
    else:
        assert not result["drafts"]


def test_experience_rules_cover_branch_specific_evidence_and_merges():
    extraction = experience.prompt({"experience_limit": "123"})
    assert "identifying the object" in extraction and "execution plan" in extraction
    assert "existing acceptance criteria" in prompts.EXP_MERGE
    assert "fallback procedures" in prompts.EXP_MERGE


def test_experience_requires_a_material_benefit_before_extraction():
    system, _ = split_prompt(experience.prompt({"experience_limit": "400"}))
    instructions, empty_result, _ = system.partition('{"drafts":[]}')
    assert empty_result
    for rule in (
        "with and without this memory",
        "SIGNIFICANTLY reduce",
        "SIGNIFICANTLY improve",
        "at least one",
        "For example, reusing an experience might save more than 8 interactions between the Agent and tools, save more than 2,000 tokens, or prevent",
    ):
        assert rule in instructions
    checks = system.partition("## Checks before output")[2]
    assert "what work it would save or what specific error it would prevent" in checks


def test_experience_prompt_distinguishes_team_rules_and_progress():
    system, _ = split_prompt(experience.prompt({"experience_limit": "400"}))
    assert "scope, exceptions and subsequent changes, withdrawals or reinstatements" in system
    assert "verifiable project progress explicitly reported by a member or the Agent" in system
    boundary = system.index("Identify the memory type before assessing reuse value")
    feedback = system.index("2. Human feedback")
    exclusion = system.index(
        "never extract a team decision (decision) or task progress (timeline) as an experience"
    )
    checks = system.index("## Checks before output")
    assert system.index("- experience") < boundary < feedback < exclusion < checks
    assert (
        "Discard it if it merely restates a team decision (decision) or task progress (timeline)"
        in system[checks:]
    )


@pytest.mark.parametrize("budget", [300, 10000])
def test_experience_merge_keeps_the_source_request_after_a_language_switch(budget):
    request = "请检查导出。"
    answer = "先查连接池上限"
    later = "Now check the build."
    messages = [
        row("q", "user", request, turn_id="1"),
        row("a", "assistant", answer, turn_id="1"),
        row("b", "user", later, turn_id="2"),
        row("c", "assistant", "Build report. " * 30, turn_id="2"),
    ]
    draft = {
        "kind": "experience",
        "message_id": "a",
        "content": answer,
        "quote": answer,
        "card": {"task": "导出超时", "problem": "连接不足", "apply_steps": "1. " + answer},
    }
    hub = Writer(
        {"episode_summary": "导出", "drafts": [draft]}, {"episode_summary": "Build", "drafts": []}
    )
    result = extract_episode(
        hub, {"id": "episode"}, messages, input_budget=budget, entry_types={"experience"}
    )
    assert result["user_language_sample"] == later
    (extracted,) = result["drafts"]
    plan = _experience_plan()
    episode = plan["assignments"][0]["episodes"][0]
    episode.update(drafts=[extracted], user_language_sample=later)
    seen = []

    class Hub:
        def write(self, scope, prompt, inputs, placeholders):
            seen.append(json.loads(placeholders["{{new_card}}"]))
            return [{"action": "add", "target_id": None, "card": None, "reason": "independent"}]

    prepare_merge(Hub(), plan)
    assert seen[0]["user_language_sample"] == request
    assert "user_language_sample" not in extracted["card"]


def test_language_fallback_excludes_newer_requests_in_a_backfilled_conversation():
    earlier = row("q", "user", "请检查导出。", chat_time="2026-11-18")
    future = row("future", "user", "Switch to the build.", chat_time="2026-11-20")
    messages = [row("m", "user", "pytest -q", chat_time="2026-11-19")]
    hub = Writer({"episode_summary": "", "drafts": []})
    extract_episode(
        hub,
        {"previous": {"user_language_sample": future["content"]}},
        messages,
        [earlier, future],
        entry_types={"experience"},
    )
    assert hub.inputs(experience.SCOPE)[0]["user_language_sample"] == earlier["content"]
