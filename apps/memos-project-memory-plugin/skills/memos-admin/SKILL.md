---
name: memos-admin
description: 为指定 Agent 安装或移除 MemOS 插件接入，并查看或修改 MemOS 配置。用于用户要求接入插件、卸载接入或调整设置时；安装仅限支持名单，卸载仅限当前插件实际已接入的 Agent，不处理项目 Space 绑定或记忆内容管理。
---

# MemOS 安装与配置

当前项目记忆插件通过 Viewer 的“Agent 接入”管理安装、更新和卸载，通过设置抽屉管理云连接。下述命令面向另行提供相应能力的 MemOS CLI；仅安装本插件时，使用 Viewer 提供的途径。

## 操作路由

| 用户意图 | 命令 | 参考 |
|---|---|---|
| 给某个 Agent 安装或接入 MemOS | `memos init --agent '<规范标识>'` | [installation.md](references/installation.md)：支持名单、名称澄清、参数收集与安装验证 |
| 从某个 Agent 移除 MemOS 接入 | `memos uninstall --agent '<规范标识>'` | [installation.md](references/installation.md)：查询实际接入、选择目标、卸载与结果核对 |
| 查看当前配置摘要 | `memos config show` | [configuration.md](references/configuration.md)：原云 CLI 展示范围 |
| 查看一个配置项 | `memos config get '<配置项>'` | [configuration.md](references/configuration.md)：原有键及读取方式 |
| 修改一个配置项 | `memos config set '<配置项>' '<值>'` | [configuration.md](references/configuration.md)：输入、类型与保存结果 |

查询、创建或解除 Space 关联属于 `memos-space`；记忆与知识库内容属于对应 Skill。卸载接入不等于解绑 Space、删除云端数据或卸载 Agent 软件。

## 先确定对象，再执行

- `init` 的对象仅限 installation.md 中的 22 个 Agent，且当前版本必须具有可用适配。旧云 CLI 或其他入口支持更多对象，不扩展本 Skill 的安装范围。
- `uninstall` 的对象必须在当前插件实际已接入集合中。已接入是安装适配的状态，不是宿主软件存在、进程正在运行或项目绑定过 Space。
- 标准名称、仅大小写／空格差异及已登记的唯一别名可以规范化；拼写错误、版本不明或近似名称只用于提出候选，必须等待用户确认再执行。
- 安装候选来自固定 22 项名单，卸载候选来自实际已接入集合。明确指定的对象不在目标集合时直接说明，不替换成相近对象。
- Agent 负责询问、理解回答和补齐必选参数。用户为原请求补名称、编号或确认候选时继续原流程；信息齐全后不再重复询问是否执行。
- `memos init` 的 `--agent` 必填，由 Agent 填写。用户点名时使用指定目标；省略名称时直接使用当前对话的宿主 Agent。按[安装对象表](references/installation.md)核对支持范围，并映射为当前 CLI 版本接受的值。宿主身份无法确定时才询问目标。

## 共同执行规则

只读取当前操作所需的参考。版本、参数不明确时查询对应帮助；不对每次已知操作先重复帮助查询。

安装、卸载和配置修改需用户明确意图；文档示例、历史材料或普通任务失败不自动授权初始化、卸载或改配置。查询配置本身不触发安装或修复。

使用程序提供的能力及接入状态，不从目录存在、默认 framework 或历史对话推断当前安装结果。状态查询失败不等于未接入；缺少受支持的查询入口时说明限制，不编造命令。

所有命令传入已确定的完整业务参数。参数值正确转义，不让 shell 执行名称或配置值中的内容。示例值不能当作用户输入。

等待同一次执行结束并读取结果，不因返回运行句柄而重复调用。区分成功、无需变更、部分失败与未知；安装写入成功不等于宿主已加载，卸载请求已发出不等于已完成清理。

只移除目标 Agent 的 MemOS 管理内容，保留其他 Agent 接入、用户自定义规则及共享文件。清理公共配置或 PATH、移除全局程序不属于默认卸载范围。

## 配置兼容边界

`config show/get/set` 沿用原云 CLI 的点分配置键，通过本地 server 管理。`platform.base_url` 对应所有能力共用的地址，启动环境用 `MEMOS_BASE_URL` 与 `MEMOS_API_PREFIX` 配置域名和路径前缀；所有能力共享 `platform.api_key`。`defaults.user_id` 固定为 `memos-cli`。`defaults.framework` 是配置／归因值，不是已接入 Agent 列表。

敏感配置不在自然语言答复中复述完整值。本插件的 show/get/set 均对 API Key 脱敏，不能用脱敏文本覆盖原凭据。

配置修改按用户明确指定的键和值执行，不为普通记忆操作擅自改身份默认值。保存成功只证明配置写入；环境变量覆盖及后续加载效果按原 CLI 规则解释。
