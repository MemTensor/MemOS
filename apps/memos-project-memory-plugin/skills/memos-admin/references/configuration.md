# 配置：config show / get / set

通过本地 server 沿用原云 CLI 的点分配置键；个人与项目共用一个地址和 Key，`user_id` 固定为 `memos-cli`。支持 `--format json|text`。以下提到的旧命令行为仅作迁移背景，以当前插件约定为准。

## 选择命令

| 用户需求 | 命令 | 必选参数 |
|---|---|---|
| 查看当前配置摘要 | `memos config show` | 无 |
| 查看单个配置项 | `memos config get '<key>'` | 配置项路径 |
| 修改单个配置项 | `memos config set '<key>' '<value>'` | 配置项路径、值 |

只问缺少的参数；用户已经明确键和值时直接执行。自然语言配置名称只有在明确对应现有键时才映射，不创造别名字段。仅查看配置不授权修改或重新初始化。

## show：查看原有摘要

```sh
memos config show
```

原云 CLI 展示 API Key 的已有掩码摘要或未设置、Base URL、Source、Framework；满足其展示条件时显示默认 User ID、Conversation ID、Agent ID、App ID、Run ID 和 Multi-view 状态。

配置不是安装／绑定状态列表，不能用 framework 推断某个 Agent 已接入。当前插件支持 `--format json|text`，JSON 保留统一的 `ok/status/data/error` 结果。

## get：按点分路径读取

```sh
memos config get platform.base_url
memos config get defaults.user_id
```

`memos config get platform.api_key` 返回凭据是否存在的脱敏值，不返回完整 Key。show/get/set 均不回显完整凭据。

现有叶子配置项如下，保留原有键名，不在本 Skill 改名或新增限制：

| 配置项 | 原有含义／类型 |
|---|---|
| `platform.api_key` | 云服务 API Key，字符串 |
| `platform.base_url` | 所有能力共用的云服务 API 地址，字符串 |
| `defaults.user_id` | 固定为 `memos-cli`，其他值会拒绝 |
| `defaults.conversation_id` | 默认会话 ID，可空字符串字段 |
| `defaults.framework` | 默认框架归因，可空字符串字段 |
| `defaults.agent_id` | 默认 Agent ID，可空字符串字段 |
| `defaults.app_id` | 默认应用 ID，可空字符串字段 |
| `defaults.run_id` | 默认运行 ID，可空字符串字段 |
| `defaults.multi_view_enabled` | 多视图开关，布尔值 |

身份默认值属于旧云配置能力，只有用户明确要求调整时才操作；不要为了其他 Skill 的路由或权限失败而自行更换这些值。安装对象白名单不应被错误地当作 framework 配置值的新枚举。

## set：传入键和值

原 README 示例：

```sh
memos config set defaults.user_id memos-cli
```

用户标识固定，不能改为其他值。其他例子：

```sh
memos config set platform.base_url '<用户指定的服务地址>'
memos config set defaults.multi_view_enabled true
```

键和值都是位置参数，值由 CLI 接收并按原模型处理。不要额外假定存在 unset/reset、JSON 批量输入、空值专用语法或新增键。类型和值有问题时按实际错误补正；不要以“字符串能传入”推断所有设置都能接受任意文本。

原云 CLI 的 `~/.memos/config.yaml` 在首次升级时仅导入凭据及身份默认值；插件之后通过 server 保存到插件数据目录的 `config.json`。不要绕过 CLI 重写配置文件。敏感项始终脱敏。

## 环境覆盖与生效解释

server 环境变量覆盖文件：`MEMOS_BASE_URL` 配置域名基址（默认 `https://test-memos-playgroud.memtensor.cn/api`），`MEMOS_API_PREFIX` 配置路径前缀（默认 `/openmem/v1`），拼接后的地址供所有能力共用。共用 `MEMOS_API_KEY`。保留 `MEMOS_CONVERSATION_ID`、`MEMOS_FRAMEWORK`、`MEMOS_AGENT_ID`、`MEMOS_APP_ID`、`MEMOS_RUN_ID`、`MEMOS_MULTI_VIEW_ENABLED`；不再由 `MEMOS_USER_ID` 改变固定用户。环境覆盖不落盘，运行中的 server 需重启才读取新的环境。

因此 set 写入成功不保证后续 get/show 一定显示该文件值：有效环境变量可能覆盖它。出现差异时说明这一可能来源，按用户排障范围检查；不要反复 set 或擅自移除环境设置。show 的 framework 还可能来自运行环境检测。

原 set 是加载配置后修改并保存整个配置对象，不保证只改动磁盘文本中的一行，也不承诺跨进程热更新。报告已保存的配置项，是否需要宿主重新加载按实际集成行为说明。

## 结果与错误

读取后回答用户关心的配置；设置成功后说明具体配置项已保存，不声称云端连接、记忆检索或所有宿主已验证正常。用户要求确认时可回读相应非敏感值，留意环境覆盖。

无效键、类型错误、文件写入失败等以 CLI 实际退出状态和输出为准；不能只看到部分文本就报告成功。缺少参数先询问，不用不完整命令制造交互。配置失败不自动触发 init/uninstall，也不修改其他 Agent 接入。
