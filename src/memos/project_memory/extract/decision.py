"""decision 抽取：提示词、输出字段与偏好过滤。

只改这一类时只动这个文件：`RULE` 是判定什么算 decision 的规则，`FIELDS` 是它独有的字段，
`filter_preferences` 是抽好后对个人偏好的二次过滤。
"""

from __future__ import annotations

from typing import Any

from memos.project_memory.judge import ROUTE_JEV, Answer

from .common import CITATION_RULE, COMMON_RULE, TAIL, frame


KIND = "decision"
SCOPE = "episode.extract.decision"
LABEL = "decision（成员确定的团队做法）"
LIMIT = "decision"

RULE = """decision 只记范围内的规则、对外约定和共同约定。对 Agent 回复格式或表达方式的要求、一次性的局部实现、
执行步骤、未采纳的方案和未决事项都不是 decision，不要输出。成员对某个具体对象（配置、数值、时点、阈值）
给出明确结论时才是 decision。
以下也不是 decision：复述已有的结论，或要求在 README、文档、注释里写明已有结论（如“README 里写明金额还在 journal 正文”）；
对记忆系统本身或 Agent 记录方式的规定（如“只要改了文件就算冲突”“哪些事该记、哪些不记”）；
实现时的执行步骤（如“目录没有就先建，再写文件”）。
成员一句话里给出几条能各自改动的规则或取值（不同对象或条件，如顺序和例外处理、温度和保存时长），
每条单独输出一个 decision，content 只写这一条；“先到为准”这类连接条件随相关的那条保留。
content 可以改用同一轮 Agent 回复里的规范写法或示例（如把“东八区”写成 UTC+8，写出示例文件名），
最好在 context 里引用 Agent 那句原话；同一轮里谁都没说过的取值不要写。
成员的原话带有原因（因为、由于、考虑到某个具体问题）时，把原因随结论写进 content，只取原话里的原因。
"""
FIELDS = """decision 可带 category。
"""
PREFERENCE_RULE = """成员表达个人偏好（“我想”“我喜欢”“希望…”）或一次性的主观选择（“这次先用这个”）不是 decision，
不要输出；抽取后还会再核一次，把这类草稿过滤掉。
"""

_PROMPT = frame(KIND, LABEL, [PREFERENCE_RULE, RULE, FIELDS, COMMON_RULE, CITATION_RULE, TAIL])

# The preference check: one yes/no question per draft, answered by Jev.
PREFERENCE_QUESTION = (
    "这句话是说话者个人的偏好、喜好或一次性的主观选择（如“我想…”“我喜欢…”“希望…”“这次先用…”），"
    "而不是团队要长期遵守的做法、规则或取值吗？"
)


def prompt(limits: dict[str, str]) -> str:
    return _PROMPT.replace("{decision_limit}", limits.get(LIMIT, ""))


def preference_questions(drafts: list[dict]) -> dict[str, dict[str, Any]]:
    """One `is_preference` question per decision draft, keyed by the draft's id."""
    return {
        f"preference:{draft['draft_id']}": {
            "type": "noul",
            "route": ROUTE_JEV,
            "question": PREFERENCE_QUESTION,
        }
        for draft in drafts
    }


def is_preference(answers: dict[str, Answer], draft: dict) -> bool:
    return bool(answers.get(f"preference:{draft['draft_id']}") and
                answers[f"preference:{draft['draft_id']}"].is_yes)  # fmt: skip
