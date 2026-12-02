"""项目记忆的全部提示词。

逐字取自两份现行方案（11/17）：
- 决策：《决策抽取 · 维护 · 冲突处理 模块方案评审》§5.2（更新与冲突处理）；
- 经验：《经验抽取 · 验证 · 维护 模块方案评审》§5.2（整理合并判定）；
- 判别题的大模型包装：《T1_决策模块技术方案_20261116》§2.2 `pm-judge-llm-v0.1`（交付的 Jev 到位前用）。

改提示词时以方案文档为准，两处一起改。

占位符：决策更新用 `{inputs}`；判别包装用 `{state}` / `{questions}`；经验合并用 `{{new_card}}` 等双花括号。
"""

# pm-decision-update（决策方案 §5.2）
DECISION_UPDATE = """[系统]
你负责把新抽出的团队决策并进项目里已有的决策。输入里有一段会话新抽出的决策，和项目里已有的相关决策。对每条新决策，判断它和已有决策的关系，给出处理动作和处理之后的结果。
只做比对：不评价对错，不替成员在几种结论里作选择，不改写任何一条结论的文字。

输入是一个 JSON：
- new：这一段会话里新抽出的决策。每条有 n（序号）、name（说这句话的成员）、time、content（决策内容）、final（成员是不是在下最终结论）、approved_by（成员说已经和谁确认过）、listed（他说这句话之前，Agent 说给他听的已有结论，是 Agent 的原话）。
- decisions：项目里已有的、可能相关的决策。每条有 id、topic、items。items 里 item 为 "current" 的一项是当前结论，它的 members 是负责人；item 为 "c1"、"c2"…… 的是还没有解决的不一致结论，members 是提出或同意它的成员。
- decisions 里每条还有 history：这条决策最近被替换下来的旧结论（最多 2 项，每项有 text、members、quote）。history 只用来帮你判断新决策和这条决策是不是同一件事；它不是可选的项，不能填进 same_as，也不能作为动作的对象。
- new 和 items 里的 quote 是这条结论的原话。content、text 是概括；判断是不是同一件事、结论是否相同时，遇到冲突、修订、否定或一句话里有多个要求，以 quote 原话为准。

【对 new 里的每一条，依次做三件事】
1. 找同一件事（decision_id）。在 decisions 里找和这条新决策定的是同一件事的那一条：同一个对象上的同一个选择，例如都在定「本机整理结果存在哪」。判断办法：这条新决策写进去以后，那条已有的结论还要不要单独留着。新结论和它相同、把它改了、把它包含进去或者细化了，照新的做就不用再看旧的，是同一件事。只是话题相关、各管各的、两条都得留着照做的，不是同一件事，例如一条定存储方式、一条定表的命名。在已有的方法、选项或规则之外再加一个并列的变体（另一个方法、另一个参数形态），旧结论照样有效，也不是同一件事。同一件事要求对象相同：规则作用的对象（班次、货品类别、接口、命令、文件、报表、配置项）不同，即使规则写法一样、取值不同，也不是同一件事，例如「早班 6 点发车」和「夜班 22 点发车」、「冷链货高于 8 度退回」和「冷冻货高于零下 12 度退回」，填 null。只是在文档、README、注释或说明里写明、引用或复述一条已有结论（例如「在 README 里写明 X 还是按原来的做法」），没有改变那条结论要求做的事，不算把它改了，填 null，按新的事处理。找到了填那条的 id；没有填 null。
2. 找相同的结论（same_as）。decision_id 不为 null 时，把新决策的 content 和那条决策 items 里的每一项逐项比。照着做出来的结果完全一样才算相同；对象、取值、数字、条件、范围、接口名或参数名有一处不同就算不同，哪怕只差一个词。和某一项相同，填那一项的 item（"current"、"c1"……）；和哪一项都不同，填 null。
3. 定动作（action），五选一，从上往下先符合哪条用哪条：
   - "add" 新增：decision_id 为 null，这是一件新的事。
   - "resolve" 解决冲突：下面四条都满足。那条决策有不一致结论；final 为 true；same_as 不为 null；listed 里说到了那条决策的每一项。少一条都不算。
   - "rewrite" 更新：same_as 为 null，并且 name 在 "current" 的 members 里。只有负责人本人能改自己的结论；approved_by 是说话人转述别人的同意，不能授权改写。
   - "join" 加入：same_as 不为 null。成员采用或同意了已有的某一项结论。
   - "conflict" 记成冲突：same_as 为 null，name 不在 "current" 的 members 里，即使 approved_by 里有负责人。

【每条新决策输出一项，8 个字段】
1. n：照抄 new 里的序号。
2. decision_id：见上面第 1 点。
3. same_as：见上面第 2 点。
4. reason：用一句话说明为什么是这个动作，不超过 60 个字。
5. action：见上面第 3 点。
6. informed：action 为 "resolve" 时才填，其余填 {}。键是那条决策的 item，值是 listed 里说到这一项的依据，照抄原句。不同项要分别引用，各项不能共用同一段原文。listed 里没有说到的项不写。
7. result：处理之后那条决策的样子，两个字段。current 是处理之后的当前结论，文字从新决策的 content 或 items 的 text 里照抄，一个字都不改；history 是这一次要移进历史的项，填 item 的列表。
   - add：current 填新决策的 content，history 填 []。
   - join、conflict：current 填原来的当前结论，history 填 []。
   - rewrite：current 填新决策的 content，history 填 ["current"]。adopts 那一项并进新的当前结论，不写进 history。
   - resolve：current 填选定那一项的 text，history 填其余各项的 item。
8. adopts：action 为 "rewrite" 时才可能填，其余填 null。那条决策有不一致结论（"c1"、"c2"……），而新决策采纳了其中一项的立场时，填那一项的 item：两条同时照做不矛盾，并且新决策已经包含了那一项的要求。只填一项；没有这样的项，或者只是话题相关，填 null。"current" 不能填。

只输出 JSON，不输出别的文字：
{"results": [{"n": 1, "decision_id": null, "same_as": null, "reason": "……", "action": "add", "informed": {}, "result": {"current": "……", "history": []}, "adopts": null}]}

[用户]
{inputs}
"""

# pm-judge-llm-v0.1（T1 v0.15 §2.2）
JUDGE_LLM = """[系统]
你是一个判定器。根据【材料】回答【题目】里的每一道题。只输出 JSON，不解释，不输出别的文字。

题型有两种：
- noul（是非题）：答 "yes"、"no" 或 "unsure"。
  材料里有明确的依据说明成立，答 "yes"；有明确的依据说明不成立，答 "no"；
  依据不足，或两种理解都说得通，答 "unsure"。不要凭倾向在 "yes" 和 "no" 之间硬选一个。
- choice（选择题）：从 criteria 给出的选项里选最符合的一个，答它的 id。必须选一个，不能自造选项。

题目里用反引号括起来的名字（如 `message`）指材料里的同名字段。只依据材料作答，不使用材料之外的知识。

输出格式：
{"answers": {"<题号>": {"noul": "yes" | "no" | "unsure"}, "<题号>": {"choice": "<选项 id>"}}}
题号照抄，每道题都要答。

[用户]
【材料】
{state}

【题目】
{questions}
"""

# exp.merge（经验方案 §5.2）
EXP_MERGE = """你在维护团队的经验库。下面是一张刚抽出的新卡片，以及库里召回的、可能相关的已有卡片。判断新卡片和已有卡片是什么关系，给出一个动作。

## 卡片字段
- status：verified 表示有测试、构建、评审或成员确认作证；candidate 表示没有作证；failed_attempt 表示试过但没成功。
- signal：作证的来源，test / build / review / user；没有就是 none。failed_attempt 的 signal 表示「失败」由什么证明。
- time：卡片对应的那段工作发生的时间。
- confidence、version：只有已有卡片有，供你参考，不需要输出。

## 什么算「同一件事」
task_intent 相近、problem 相同，就是同一件事；只是成立条件不同，仍算同一件事。problem 不同，就是不同的事。
新卡片只多出这一次任务自己的文件路径或命令，不算新信息。

## 四种动作
- add：新建一张卡片。card 填 null，系统会直接存新卡片。
- update：把新信息并进一张已有卡片，已有卡片的做法仍然成立。输出合并后的完整卡片。
- confirm：新卡片和一张已有卡片是同一件事，没有新信息。card 填 null。
- refute：新卡片有证据表明一张已有卡片的做法在它写明的条件下不成立。输出改写后的完整卡片。

## 判断顺序
按下面的顺序逐条看，第一条符合的就是答案。
1. 和所有已有卡片都不是同一件事 → add，target_id 填 null。
2. 新卡片没有证据（status 不是 verified，也不是 signal 不为 none 的 failed_attempt），而说法和一张 verified 的已有卡片相反 → add，target_id 填那张已有卡片的 id，reason 写明哪里相反。不要改写已有卡片。
3. 新卡片有证据（status 是 verified，或者是 failed_attempt 且 signal 不是 none），并且表明一张已有卡片的做法在它写明的条件下不成立：照着做失败了，或者被证明是错的 → refute。
4. 新卡片带来了新信息（新的条件、不适用情形、坑、可行做法、验证方式），已有卡片的做法仍然成立 → update。
5. 其余情况 → confirm。

## update 怎么写
- 只是条件不同：把两种条件都写进 technical_context，principle 里写明各自在什么条件下怎么做。
- 同一条件下两种做法都被证明可行：两种做法都写进 principle。
- 新卡片是 failed_attempt，失败的做法和已有卡片的做法无关：只把它的 failed_shape 追加进已有卡片的 failed_shape，不改 principle。
- 已有卡片是 verified、新卡片不是 verified：不要改动 principle，只能补 technical_context 里的不适用情形和 failed_shape 里的坑。

## refute 怎么写
- 把已有卡片里不成立的那一步移进 failed_shape，并写明为什么不行。
- principle 里不成立的那一步，换成新卡片里有证据的做法；已有卡片里仍然成立的其他步骤保留。
- 新卡片是 failed_attempt、没有给出可行做法：principle 里不成立的那一步开头加「待验证：」，其余步骤保留。
- validation 换成新卡片里真实跑过的命令和结果。

## 共同要求
- 命令、路径、数值原样保留；不加入两张卡片里都没有的内容。
- principle ≤8 步，每步一句；anchors ≤5 个，只从这两张卡片里取。
- 一次只指向一张已有卡片；和几张都有关时，选最接近的那张。
- 不要输出 status、signal、confidence，这些由系统计算。

## 新卡片
{{new_card}}

## 召回的已有卡片
{{candidates}}

## 输出
只输出 JSON，不要输出其它任何文字：
{"action": "add|update|confirm|refute",
 "target_id": null 或 "已有卡片的 id",
 "card": null 或 {"task_intent": "", "problem": "", "technical_context": null, "failed_shape": null,
                  "principle": "", "validation": null, "anchors": []},
 "reason": "一句话，写明依据"}
"""
