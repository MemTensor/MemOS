"""experience 抽取：提示词、经验卡片字段与 Agent 笔记的用法。

调优经验抽取只动这个文件；`NOTE_RULE` 只在 experience 启用时随提示词发出。
"""

from __future__ import annotations

from .common import CITATION_RULE, COMMON_RULE, TAIL, frame


KIND = "experience"
SCOPE = "episode.extract.experience"
LABEL = "experience（有场景与证据的经验）"
LIMIT = "experience"

RULE = """experience 记排查或试错后得到的、可复用的做法：先查什么、哪种做法行不通及原因，必须有这一段的证据。
"""
FIELDS = """experience 可带 card（task_intent、problem、technical_context、failed_shape、principle、
validation、signal、status）；signal 和 status 只能来自原始证据。省略标记不是证据。
"""
NOTE_RULE = """experience_notes 是 Agent 在回复里用 <experience_note> 记下的经验，正文中以 [experience_note id] 标出位置。
抽取 experience 时把它当作重要参考，但仍要对照执行结果、工具输出和成员原话核实，核实不了的部分不要写进卡片；
依据某条 note 的 experience 填 note 为它的 id，quote 可以逐字引用 note 原文，message_id 取 note 所在的消息。
"""

_PROMPT = frame(KIND, LABEL, [RULE, FIELDS, NOTE_RULE, COMMON_RULE, CITATION_RULE, TAIL])


def prompt(limits: dict[str, str]) -> str:
    return _PROMPT.replace("{experience_limit}", limits.get(LIMIT, ""))
