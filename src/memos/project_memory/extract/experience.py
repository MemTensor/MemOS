"""experience 抽取：提示词、经验卡片字段与 Agent 笔记的用法。

调优经验抽取只动这个文件；`NOTE_RULE` 只在 experience 启用时随提示词发出。
"""

from __future__ import annotations

from .common import CITATION_RULE, frame


KIND = "experience"
SCOPE = "episode.extract.experience"
LABEL = "experience（有场景与证据的经验）"
LIMIT = "experience"

RULE = """experience 记排查或试错后得到的、可复用的做法：先查什么、哪种做法行不通及原因，必须有这一段的证据。
只把这次真正执行过、有结果支撑的内容写成经验；读代码得出的猜测、没有跑过的建议只能是 candidate，
不要写成 verified。一条 experience 只讲一件事；一次任务里有两个互不相关的教训时，分开输出两条。
"""
FIELDS = """## card：经验卡的字段
experience 的 card 是一张可复用的经验卡，字段名固定为下面八个，不能改名或增删：
- task_intent（必填）：这张卡服务于什么任务，写成简短的名词短语或动宾短语，例如「定位接口超时」
  「给导出任务加失败重试」。它同时是检索键和合并判定的依据：要能匹配同一类任务，
  不要写只属于这一段的文件名、命令、成员名或一次性取值。
- problem（必填）：这次遇到的具体问题、症状或风险，例如「导出偶发超时，日志显示连接池耗尽」。
  task_intent 相近且 problem 相同，才算同一件事；problem 不同就是不同的经验。
- technical_context（可选，字符串或 null）：做法成立的条件，例如版本、环境、配置、前提、不适用的场景。
  只是条件不同不改变卡片身份；没有就写 null。
- failed_shape（可选，字符串或 null）：试过但没有成功的做法，以及失败的原因或表现；没有就写 null。
- principle（必填）：可复用的做法，用「1. …\\n2. …」编号，一步一句，最多 8 步；
  命令、路径、数值原样保留；不写成员名、时间和只属于这一段的进展。不要写成一段散文。
- validation（可选，字符串或 null）：这次实际验证的做法和结果，逐字取自工具输出或 Agent 回复，
  例如「pytest tests/test_export.py：12 passed in 0.8s」。只在经验笔记里提到、
  没有执行结果支持的验证不算；没有就写 null。
- signal（可选）：validation 由什么作证，只能是 test / build / review / user / none，
  并与 validation 对应；没有 validation 就写 none，不要根据语气推断。
- status（可选）：verified（有 test/build/review/user 作证）、failed_attempt（试过但失败，且有证据）、
  candidate（其余情况）。status 和 signal 只能来自原始证据；
  「…[省略]…」是输入被截断的标记，不是证据。
"""
NOTE_RULE = """## experience_notes
experience_notes 是 Agent 在回复里用 <experience_note> 记下的经验，正文中以 [experience_note id] 标出位置。
抽取 experience 时把它当作重要参考，但仍要对照执行结果、工具输出和成员原话核实，核实不了的部分不要写进卡片；
依据某条 note 的 experience 填 note 为它的 id，quote 可以逐字引用 note 原文，message_id 取 note 所在的消息。
"""
SCHEMA = """## 输出
只输出这一个 JSON 对象，不要代码块标记，不要解释：
{"drafts": [{
  "kind": "experience",
  "message_id": "<本段消息 id>",
  "quote": "<逐字原话>",
  "content": "<这条经验，≤{experience_limit} 字>",
  "origin": "member | adopted | delegated",
  "note": "n1",
  "citations": ["a1"],
  "card": {
    "task_intent": "<任务>",
    "problem": "<问题>",
    "technical_context": null,
    "failed_shape": null,
    "principle": "1. <一步>\\n2. <一步>",
    "validation": null,
    "signal": "none",
    "status": "candidate"
  }
}]}
没有内容的可选字段可以省略或用 null；card 里只写上面列出的字段，
不要写 confidence、version 等由系统维护的字段，status 和 signal 的取值必须与 validation 一致。
"""

_PROMPT = frame(KIND, LABEL, [RULE, FIELDS, NOTE_RULE, SCHEMA, CITATION_RULE])


def prompt(limits: dict[str, str]) -> str:
    return _PROMPT.replace("{experience_limit}", limits.get(f"{LIMIT}_limit", ""))
