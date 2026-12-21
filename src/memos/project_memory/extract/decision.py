"""decision 抽取：提示词与输出字段。

原版使用这里的 `RULE` 和 `FIELDS`。按空间维护状态时使用 `decision_prompts.EXTRACT`。
抽好后的准入（个人偏好、提问/征询）在 `extract/gates.py`，由 Jev 统一判断。
"""

from __future__ import annotations

from memos.project_memory.config import all_decisions, decision_partial_enabled
from memos.project_memory.decision_prompts import EXTRACT, EXTRACT_PARTIAL

from .common import CITATION_RULE, frame


KIND = "decision"
SCOPE = "episode.extract.decision"
LABEL = "decision（成员确定的团队做法）"
LIMIT = "decision"

RULE = """逐字引用成员原话，保留原始数字、单位、路径和标识符。只引用成员发言之前提出且被明确采纳的方案，禁止用后发回复补全决策。
decision 只记范围内的规则、对外约定和共同约定。对 Agent 回复格式或表达方式的要求、一次性的局部实现、
执行步骤、未采纳的方案和未决事项都不是 decision，不要输出。成员对某个具体对象（配置、数值、时点、阈值）
给出明确结论时才是 decision。
成员提问、征询做法、描述目标或提出希望（如“要怎么处理呢”“我想让…”）时不是 decision；
要等成员对某个具体做法作出判断、采纳或确认后才记，quote 用成员这句判断或采纳的原话。
Agent 提出方案而成员尚未明确采纳时，方案不是 decision。成员只是继续交代相邻的另一件事、
没有对方案表态（如“探针相关的删除吧，然后原来的两个目录移动到对的地方”），也不是采纳。
成员采纳 Agent 方案时，quote 必须是成员明确采纳的原话（如“就按这个”“可以”“改为…”），
方案原话放进 agent_citations；quote 里没有采纳语义时不要输出 origin=adopted 的草稿。
content 必须由成员 quote 直接推出：quote 没提到的对象、状态、做法或取值不得写进 content；
只在 Agent 回复里出现的结论，即使填进了 agent_citations，也不能变成 decision。
以下也不是 decision：复述已有的结论，或要求在 README、文档、注释里写明已有结论（如“README 里写明金额还在 journal 正文”）；
对记忆系统本身或 Agent 记录方式的规定（如“只要改了文件就算冲突”“哪些事该记、哪些不记”）；
实现时的执行步骤（如“目录没有就先建，再写文件”）。
明确只在本次、当前分支或某成员个人环境生效的例外留在摘要及原文，不写成团队 decision。
正式更新团队约定则保留新的取值、适用范围与原话给出的生效时间，用宣布变更的成员原文作证。
成员修改已有取值时，quote 引用包含“改为、调整、换成、以…为准”的成员原话（可以是跨行的连续原文），
content 保留这层修改关系；不要把一条更正拆成丢掉修改说法、只留取值的几条。
只拆分相互独立的事项。围绕同一操作或配置的权限、取值、条件、例外、变更和最终结论合成一条 decision，
即使各字段以后可以分别修改。只有分别约束不同操作或制度、可以独立执行时才拆分。
拆分后逐条检查，不看会话、标题或其他条目也要能读懂。每条都写明具体对象、适用范围和执行结论，
用有依据的名称替代“它”“这个方案”等指代。变更要写清已知的原值和新值，不推测原因或后果。
同一限制的补充说明放在一起。仅拒绝未采纳的提议、未改变现行做法时，不单列一条 decision。
content 可以使用成员原话或 agent_citations 里出现过的取值（如把“东八区”写成 UTC+8、写出示例文件名）；
没有被任何引文支持的 Agent 回复里的取值不要写。
content 里的路径写相对位置（如 ~/Documents/... 或仓库内相对路径），不要写成员机器上的绝对地址；
quote 仍逐字保留原话，包括其中的绝对路径。
成员的原话带有原因（因为、由于、考虑到某个具体问题）时，把原因随结论写进 content，只取原话里的原因。
"""
FIELDS = """## decision 的专有字段
- category（可选）：这条结论的类别，只能是「范围」「对外约定」「共同约定」之一。
  「范围」= 项目做什么、不做什么、适用边界；「对外约定」= 接口、数据格式、协议、对外承诺；
  「共同约定」= 团队内部做法、命名、流程、默认取值。拿不准就写「共同约定」。
- agent_citations（可选）：成员判断或采纳所依据的 Agent 原话，逐字引用，每项 message_id 与 quote。
  message_id 必须是本段里的 Agent 消息；提供的每一条都会核对，核对不过整条丢弃。
  content 里 Agent 说过、成员没直接说的取值必须来自这里，但成员 quote 本身必须已经授权这条结论；
  agent_citations 不能把一个成员没表态的方案变成 decision。
- citations（可选）：见下文 citations 一节，填 anchors 里的 id。
- content 写这一条结论本身：做什么、用什么取值、在什么条件下做。一次性的执行动作、
  某个文件当前改到哪一步、对 Agent 回复语气或格式的要求，都不是 decision。
"""
PREFERENCE_RULE = """成员表达个人偏好（“我想”“我喜欢”“希望…”）或一次性的主观选择（“这次先用这个”）不是 decision，
不要输出；抽取后还会再核一次，把这类草稿过滤掉。
"""

# 输出 schema：字段名和类型供模型照抄，不要增删。
SCHEMA = """## 输出
只输出这一个 JSON 对象，不要代码块标记，不要解释：
{"drafts": [{
  "kind": "decision",
  "message_id": "<成员消息 id>",
  "quote": "<成员的判断或采纳原话，逐字>",
  "content": "<这条结论，≤{decision_limit} 字>",
  "category": "范围 | 对外约定 | 共同约定",
  "origin": "member | adopted",
  "agent_citations": [{"message_id": "<Agent 消息 id>", "quote": "<Agent 原话，逐字>"}],
  "context": [{"message_id": "<更早的消息 id>", "quote": "<逐字原话>"}],
  "reason_quote": "<原话里的原因，逐字>",
  "citations": ["a1"]
}]}
没有内容的字段可以省略；decision 没有 card，也不要用 timeline 或 experience 的字段。
"""

_PROMPT = frame(KIND, LABEL, [PREFERENCE_RULE, RULE, FIELDS, SCHEMA, CITATION_RULE])


# Keep the stored category vocabulary compatible with the legacy reader.
_CATEGORY = {"scope": "范围", "external": "对外约定", "internal": "共同约定"}


def expand_rules(groups: list) -> list:
    """Flatten per-message rules before independent source and value checks.

    Old flat results can still be replayed. Nested data cannot change the kind or
    move a quote to a different message. Malformed drafts go through normal validation.
    """
    drafts = []
    for group in groups:
        if not isinstance(group, dict) or group.get("kind") != KIND or "rules" not in group:
            drafts.append(group)
            continue
        rules = group["rules"]
        if not isinstance(rules, list) or not rules:
            drafts.append({})
            continue
        for rule in rules:
            if not isinstance(rule, dict):
                drafts.append({})
                continue
            draft = {**rule, "message_id": group.get("message_id"), "kind": KIND}
            category = draft.get("category")
            if isinstance(category, str):
                draft["category"] = _CATEGORY.get(category, category)
            drafts.append(draft)
    return drafts


def prompt(limits: dict[str, str]) -> str:
    template = _PROMPT
    if all_decisions():
        template = EXTRACT_PARTIAL if decision_partial_enabled() else EXTRACT
    return template.replace("{decision_limit}", limits.get(f"{LIMIT}_limit", ""))
