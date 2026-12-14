"""timeline 抽取：提示词。

timeline 只有追加写入，不需要额外调优，提示词仍单独成文件，改它不影响另外两类。
"""

from __future__ import annotations

from .common import frame


KIND = "timeline"
SCOPE = "episode.extract.timeline"
LABEL = "timeline（可验证的进展）"
LIMIT = "timeline"

RULE = """timeline 只记这一段里重要的状态变化：
- 成员明确要求并已经执行、或 Agent 在本段实际完成的具体产出
  （已新增、已修改、已撤回、已修复、已完成）；
- 文档、代码、配置、任务状态因此发生的可核对变化，保留路径、文件名和格式。
一件事一条，quote 取造成该变化的成员原话或 Agent 报告原话。

以下不是 timeline：
- Agent 阅读已有代码后说出的行为描述，包括描述代码或产出已经具备的行为
  （如“已有代码有一套失败重试机制”“extract/episode.py 限制每窗口最多 4 并发”）；
- 工具输出本身的复述，或没有改变任何产出的例行中间状态（跑一条命令、看一个文件、列目录）；
- 尚未发生的计划：“会先…”“将…”“准备…”都不记，以及要等别人或某个条件的安排
  （如“ledger 不建 output 目录，等 dry-run 报告”“先不搬”）。
只在成员要求的事确实做完后记一条结果；中间步骤合进这条结果，不单独记。
"""

FIELDS = """## timeline 的专有字段
timeline 只需要 content、quote 和来源字段：
- content：一句可核对的结果，保留路径、文件名、格式、接口名和数值；
  一件事一条，几件独立的事分开输出几条。
- quote：Agent 报告这件事的原话，逐字复制；成员要求做某件事的原话不算结果，
  不要拿它当 timeline 的 quote。
- origin：通常省略，由代码按 quote 所在消息判断为 delegated；
  成员本人明确报告自己做成了某事时才填 member。
"""

_PROMPT = frame(KIND, LABEL, [RULE, FIELDS])


def prompt(limits: dict[str, str]) -> str:
    return _PROMPT.replace("{timeline_limit}", limits.get(f"{LIMIT}_limit", ""))
