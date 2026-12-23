"""Language selection for the two experience writers, independent of quoted evidence."""

import json

from unittest.mock import patch

import pytest

from memos.mem_reader.read_multi_modal import detect_lang
from memos.project_memory import prompts
from memos.project_memory._experience_language import card_language
from memos.project_memory.extract import experience, summary
from memos.project_memory.extract.episode import extract_episode
from memos.project_memory.judge import split_prompt
from memos.project_memory.merge_experience import _merge_replies
from memos.project_memory.types import ExperienceCard
from tests.project_memory.test_add_extraction import Writer, row


def _extraction_prompts(hub):
    return [
        prompt
        for (scope, _), prompt in zip(hub.calls, hub.prompts, strict=True)
        if scope == experience.SCOPE
    ]


@pytest.mark.parametrize(
    ("role", "body", "fallback", "language"),
    [
        ("user", "Please fix the export.", "已经修复了导出问题。" * 20, "en"),
        (
            "member",
            "请修复导出\nTypeError: cannot read properties of undefined\n"
            "  at exportOrders (/srv/service/export.js:12)\n[ERROR] failed to export orders\n"
            "src/services/export_orders.py export_orders_by_date",
            "Run the checks",
            "zh",
        ),
        ("user", "~~~python\nprint('hello')\n~~~\nhttps://example.org", "请调整读取批次", "zh"),
        ("user", "请检查 `load_all_orders` 的问题", "", "zh"),
        (
            "user",
            "请修复这个问题：ValueError: expected exactly one matching row in the input",
            "",
            "zh",
        ),
        ("user", "", "", "en"),
    ],
    ids=["english", "mixed", "fallback", "identifier", "inline-error", "empty"],
)
def test_extraction_uses_only_current_prose(role, body, fallback, language):
    noise = "大量无关的中文材料" * 100 if language == "en" else "unrelated English text " * 100
    messages = [
        row("s", "system", noise),
        row("m", role, body, attachments=[{"status": "done", "text": noise}]),
        row("a", "agent", fallback, tool_calls=[{"function": {"name": noise}}]),
        row("t", "tool", noise),
    ]
    hub = Writer({"drafts": [], "episode_summary": ""})
    extract_episode(
        hub,
        {"previous": {"episode_summary": noise}},
        messages,
        [row("p", "user", noise)],
        entry_types={"experience"},
    )
    (prompt,) = _extraction_prompts(hub)
    assert prompt.startswith("[system]" if language == "en" else "[系统]")
    assert hub.inputs(experience.SCOPE)[0]["episode"][0]["content"] == body


def test_one_language_before_windows_and_retries():
    messages = [
        row(
            str(i),
            "user",
            "Please investigate the failing checks. " * 30 if i == 6 else "继续",
            turn_id=str(i),
        )
        for i in range(7)
    ]
    hub = Writer({"episode_summary": ""}, {"episode_summary": "", "drafts": []})
    with patch("memos.mem_reader.read_multi_modal.detect_lang", wraps=detect_lang) as detect:
        result = extract_episode(hub, {}, messages, input_budget=300, entry_types={"experience"})
    calls = _extraction_prompts(hub)
    assert len(calls) > result["windows_done"] > 1
    assert len(set(calls)) == 1 and calls[0].startswith("[system]")
    detect.assert_called_once()


def test_summary_carries_tool_result_ids_for_failures():
    carry = summary.prompt({}).split("## carry", 1)[1]
    assert "role=tool" in carry and "original tool message id (message_id)" in carry
    assert "Do not substitute a tool_call_id" in carry


def test_experience_template_contract():
    for lang in ("en", "zh"):
        prompt = experience.prompt({"experience_limit": "123"}, lang)
        system, user = split_prompt(prompt)
        assert user.strip() == "{inputs}"
        assert "123" in system and "{experience_limit}" not in system
        start = system.index('{"drafts": [{')
        example, _ = json.JSONDecoder().raw_decode(system[start:])
        draft = example["drafts"][0]
        assert next(iter(draft)) == "admission_basis"
        parts = draft["admission_basis"].split("｜")
        assert (
            parts[0] == "type:trial"
            and parts[1].startswith("subproblem:")
            and parts[1].split(":", 1)[1]
        )
        assert parts[2:5] == ["failure_count:3", "failure_ids:m3,m7,m11", "success_id:m15"]
        assert len(parts) == 6 and parts[5].startswith("reason:")
        assert "type:feedback｜feedback_id:" in system
        negative = system.index("反例｜" if lang == "zh" else "Negative example")
        assert '{"drafts":[]}' in system[negative:start]
        assert ("导出报告失败" if lang == "zh" else "report export failed") in system[
            negative:start
        ]
        assert "m15" in system[negative:start] and "tool" in system[negative:start]
        assert ("不能把 m15" if lang == "zh" else "do not count m15") in system[negative:start]
        assert draft["card"]["validation"] and draft["card"]["validation"] != draft["quote"]
        assert draft["card"]["signal"] == "test" and draft["card"]["status"] == "verified"
        assert ("出现次数" if lang == "zh" else "occurrences") in draft["card"]["apply_steps"]
        assert ("第③项" if lang == "zh" else "criterion 3") not in system
        assert "…[省略]…" in system
        assert ("in English" if lang == "en" else "用中文") in system


@pytest.mark.parametrize("lang", ["en", "zh"])
def test_merge_reuses_new_card_language_for_all_batches_and_retry(lang):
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

    with patch("memos.mem_reader.read_multi_modal.detect_lang", wraps=detect_lang) as detect:
        assert _merge_replies(Hub(), card, []) == [{"action": "add"}]
        detect.assert_not_called()
        _merge_replies(Hub(), card, old)
    detect.assert_called_once()
    assert len(calls) == 3
    assert set(calls) == {prompts.EXP_MERGE_EN if lang == "en" else prompts.EXP_MERGE}
    assert ("each target" if lang == "en" else "逐卡") in calls[0]
    for key in ("{{new_card}}", "{{candidates}}"):
        assert calls[0].count(key) == 1


@pytest.mark.parametrize(
    "field", ["task", "problem", "apply_conditions", "apply_steps", "why", "failed_attempt"]
)
def test_each_new_card_field_can_supply_the_language(field):
    card = ExperienceCard(validation="The check passed", signal="test")
    assert card_language(card) == "en"
    setattr(card, field, "检查数据是否越界")
    assert card_language(card) == "zh"


def test_no_language_detection_for_other_memory_types():
    hub = Writer({"episode_summary": "", "drafts": []})
    with patch("memos.mem_reader.read_multi_modal.detect_lang") as detect:
        extract_episode(
            hub, {}, [row("m", "user", "Check the export.")], entry_types={"timeline", "decision"}
        )
    detect.assert_not_called()


@pytest.mark.parametrize("lang", ["zh", "en"])
def test_experience_prompts_focus_on_execution_and_feedback(lang):
    prompt = experience.prompt({"experience_limit": "123"}, lang)
    merge = prompts.EXP_MERGE if lang == "zh" else prompts.EXP_MERGE_EN
    assert ("① Agent 自主探索与试错" if lang == "zh" else "1. Independent exploration") in prompt
    assert ("② 人类反馈" if lang == "zh" else "2. Human feedback") in prompt
    for text in (prompt, merge):
        for term in (
            "项目知识",
            "项目事实",
            "项目约束",
            "project knowledge",
            "project fact",
            "project constraint",
        ):
            assert term not in text.lower()
    assert "new_card.quote" in merge
    assert ("操作细节" if lang == "zh" else "operational detail") in merge


@pytest.mark.parametrize("quote", ["检查路由表。", "不存在的方案。"])
def test_adoption_uses_the_original_proposal_across_windows(quote):
    messages = [
        row("m1", "user", "请定位接口。", turn_id="a"),
        row("f1", "tool", "未找到入口文件。", turn_id="a"),
        row("f2", "tool", "未找到对应模块。", turn_id="a"),
        row("f3", "tool", "未找到路由配置。", turn_id="a"),
        row("m2", "tool", "x" * 120, turn_id="a"),
        row("m3", "assistant", "第一种，检查路由表。第二种，查看配置文件。", turn_id="a"),
        row("m4", "user", "按第一个办。", turn_id="b"),
        row("m5", "assistant", "路由表检查通过。" + "y" * 240, turn_id="b"),
    ]
    carry = "定位入口失败 3 次：f1 文件、f2 模块、f3 路由配置。第一种 assistant id=m3 检查路由表。第二种 assistant id=m3 查看配置文件。"
    draft = {
        "admission_basis": "type:trial｜subproblem:找不到路由入口｜failure_count:3｜failure_ids:f1,f2,f3｜success_id:m5｜reason:路由表检查通过",
        "kind": "experience",
        "origin": "adopted",
        "message_id": "m4",
        "quote": "按第一个办。",
        "context": [{"message_id": "m3", "quote": quote}],
        "content": "检查路由表。",
        "card": {
            "task": "定位接口",
            "problem": "查找入口",
            "apply_steps": "1. 检查路由表。",
            "validation": "路由表检查通过。",
            "status": "verified",
            "signal": "review",
        },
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
    assert "原消息 ID" in _extraction_prompts(hub)[1]
    second = hub.inputs(experience.SCOPE)[1]
    assert second["window"]["carry"] == carry
    assert "m3" not in {msg["id"] for msg in second["episode"]}
    if quote == "检查路由表。":
        assert result["drafts"][0]["context_refs"][0]["message_id"] == "m3"
    else:
        assert not result["drafts"]


@pytest.mark.parametrize(
    ("lang", "extract_rules", "merge_rules"),
    [
        ("zh", ("多种做法分别说明选择条件", "无关测试"), ("已有的验收标准", "回退方法")),
        (
            "en",
            ("when to choose each", "unrelated tests"),
            ("existing acceptance criteria", "fallback procedures"),
        ),
    ],
)
def test_experience_rules_cover_branch_specific_evidence_and_merges(
    lang, extract_rules, merge_rules
):
    extraction = experience.prompt({"experience_limit": "123"}, lang)
    merge = prompts.EXP_MERGE_EN if lang == "en" else prompts.EXP_MERGE
    assert all(rule in extraction for rule in extract_rules)
    assert all(rule in merge for rule in merge_rules)


@pytest.mark.parametrize(
    ("lang", "rules", "checks", "discard"),
    [
        (
            "zh",
            (
                "失败原因、报错或方案不同",
                "至少有 3 次实际执行失败",
                "重跑、复现只计首次",
                "逐次可核实的失败",
                "不得填 null",
                "仅描述待解决的故障",
                "按执行顺序列出该子问题",
                "再次执行或验证仍失败",
                "不能仅凭报错关键词或退出码",
                "仅累计前窗失败时",
                "不受失败次数限制",
                "仅明确采纳而无纠正",
                "固定为 verified",
                "可用同一段结果原话",
                "整体任务完成或其他子问题成功",
                "不能用任务名称",
            ),
            "## 输出前核验",
            "无法证明满足任一路径",
        ),
        (
            "en",
            (
                "different causes, errors or approaches",
                "at least 3 failed executions",
                "unchanged approach and conditions",
                "individually supported failures",
                "never set it to null",
                "Merely describing a fault",
                "in execution order",
                "execution or verification still fails",
                "error keywords or exit codes alone",
                "only to count failures",
                "no minimum failure count",
                "adoption without correction",
                "always verified",
                "may use the same result",
                "overall task",
                "task name",
            ),
            "## Checks before output",
            "neither path is supported",
        ),
    ],
    ids=["zh", "en"],
)
def test_experience_requires_and_rechecks_admission(lang, rules, checks, discard):
    system, _ = split_prompt(experience.prompt({"experience_limit": "400"}, lang))
    instructions, _, review = system.partition(checks)
    for rule in (*rules, "window.carry", "role=tool", "tool_call_id"):
        assert rule in instructions
    assert all(field in review for field in ("failure_count", "failure_ids", "reason"))
    assert "2,000" not in system
    assert discard in review and '{"drafts":[]}' in instructions


def test_feedback_and_execution_can_support_a_later_verification():
    correction, action, result = (
        "要按编号逐一核对。",
        "已改为按编号核对。",
        "按编号核对的回归测试通过。",
    )
    messages = [
        row("u", "user", correction, turn_id="a"),
        row("a", "assistant", action + "x" * 280, turn_id="a"),
        row("u2", "user", "继续验证。", turn_id="b"),
        row("v", "tool", result + "y" * 240, turn_id="b"),
    ]
    carry = f"u {correction} a {action}"
    draft = {
        "admission_basis": "type:feedback｜feedback_id:u｜action_id:a｜success_id:v｜reason:按编号核对通过回归测试",
        "kind": "experience",
        "message_id": "v",
        "quote": result,
        "content": "按编号逐一核对",
        "context": [{"message_id": "u", "quote": correction}, {"message_id": "a", "quote": action}],
        "card": {
            "task": "核对导入",
            "problem": "总数相同仍可漏导",
            "apply_steps": "1. 按编号逐一核对。",
            "status": "verified",
            "signal": "test",
            "validation": result,
        },
    }
    hub = Writer(
        {"episode_summary": "核对导入", "drafts": [], "carry": carry},
        {"episode_summary": "核对通过", "drafts": [draft], "carry": ""},
    )
    out = extract_episode(hub, {"id": "ep"}, messages, input_budget=300, entry_types={"experience"})
    assert out["windows_done"] == 2 and out["carry"] == ""
    assert hub.inputs(experience.SCOPE)[1]["window"]["carry"] == carry
    (saved,) = out["drafts"]
    assert [ref["message_id"] for ref in saved["context_refs"]] == ["u", "a"]
    assert saved["quote"] == saved["card"]["validation"] == result
    assert '"carry": ""' in summary.prompt({})
    assert "cumulative count" in summary.prompt({})


@pytest.mark.parametrize(
    ("lang", "decision", "timeline", "exclusion"),
    [
        (
            "zh",
            "包括适用范围、例外以及后续变更、撤销或恢复",
            "成员或 Agent 明确报告、可以核对的项目进展",
            "决策、规范、约定及其变更和任务进展、执行结果本身不得抽为经验",
        ),
        (
            "en",
            "scope, exceptions and subsequent changes, withdrawals or reinstatements",
            "verifiable project progress explicitly reported by a member or the Agent",
            "Do not extract decisions, standards, conventions or their changes, progress or execution results themselves",
        ),
    ],
)
def test_experience_prompt_distinguishes_team_rules_and_progress(
    lang, decision, timeline, exclusion
):
    system, _ = split_prompt(experience.prompt({"experience_limit": "400"}, lang))
    assert decision in system and timeline in system
    assert (
        system.index("- experience")
        < system.index(exclusion)
        < system.index("admission_basis（" if lang == "zh" else "- admission_basis (")
    )
