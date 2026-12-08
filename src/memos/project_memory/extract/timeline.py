"""timeline 抽取：提示词。

timeline 只有追加写入，不需要额外调优，提示词仍单独成文件，改它不影响另外两类。
"""

from __future__ import annotations

from .common import COMMON_RULE, TAIL, frame


KIND = "timeline"
SCOPE = "episode.extract.timeline"
LABEL = "timeline（可验证的进展）"
LIMIT = "timeline"

RULE = """timeline 记 Agent 在这一段里明确报告的可验证结果：已新增、已修改、已撤回、已修复、已完成的具体产出，
一件事一条，quote 取 Agent 的原话。尚未发生的计划不是 timeline：“会先…”“将…”“准备…”都不记。
但 Agent 用“X 会…”“X 现在…”描述代码或产出已经具备的行为时（如“export.ts 会先创建 output 目录，再把价格表写成
prices.json”），这是已完成的结果，要记 timeline，保留路径、文件名和格式。还没做、要等别人或某个条件的安排
（如“ledger 不建 output 目录，等 dry-run 报告”“先不搬”）不是 timeline。
"""

_PROMPT = frame(KIND, LABEL, [RULE, COMMON_RULE, TAIL])


def prompt(limits: dict[str, str]) -> str:
    return _PROMPT.replace("{timeline_limit}", limits.get(LIMIT, ""))
