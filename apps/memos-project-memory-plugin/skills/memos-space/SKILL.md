---
name: memos-space
description: 管理当前 Agent 与项目的 MemOS Space 关联，包括列出账户空间、按项目目录查询本地绑定、创建并绑定新空间、绑定已有空间和解除绑定。用于查看账户空间、询问项目记忆存放位置或明确要求调整空间关联时；不处理记忆内容检索、云端 Space 删除或组织成员管理。
---

# MemOS 项目空间

## 当前插件的空间操作

已配置接入的 Agent 启动新会话或继续旧会话时，插件会根据可信项目目录检查绑定；未绑定时自动创建并绑定 Space，使用项目文件夹名，已有绑定则保留。该流程由插件触发，不依赖 Agent 阅读 Skill 或执行命令。成功后复用现有历史补传规则，触发初始化的普通业务轮仍正常上传。创建中或结果未知时不重复创建；最后一个 Space 解绑后，后续对话会重新触发初始化。暂停上传期间不自动初始化。

用户查看账户空间或明确要求查看、变更当前项目的 Space 关联时，使用 `memos space`。`scope=account` 查询当前 Key 的云端空间；`scope=project` 只查当前项目目录的本地绑定，跨 Agent 合并并按 Space ID 去重。项目目录由宿主自动关联，server 解析；Agent 不传路径、Agent ID 或 context。创建、绑定、解绑时，宿主提供本轮专属命令则优先使用，只替换业务参数；项目目录和 Agent 身份由宿主确定，每次使用本轮入口。

| 用户意图 | 当前插件的操作 |
|---|---|
| 查看绑定或询问记忆存放位置 | 执行 `memos space list --scope project`，展示返回的项目目录、名称和完整 Space ID。 |
| 绑定已有空间 | 用户提供完整 Space ID 后执行 `memos space bind --space-id '<Space ID>'`。缺 ID 时先用 `memos space list --scope account` 发现账户空间，再请用户选择。保留其他绑定。 |
| 新建并绑定 | 名称和领域均为选填，缺少它们时直接执行 `memos space create`，不发起补参询问。用户已明确提供名称或领域时，仅补上对应选项。 |
| 解绑 | 执行 `memos space unbind --space-id '<Space ID>'`。有完整 ID 时可离线解绑。未指定目标时先执行 `memos space list --scope project`，只从返回的绑定项中选择。指定名称时须精确、唯一匹配。 |
| 列出账号空间 | 执行 `memos space list --scope account`。server 使用当前 Key 请求云端 `/list/space`；省略 `--scope` 也默认 account。 |

```sh
memos space create
```

`--name` 和 `--domain` 各自选填。用户提供名称时使用该名称；省略名称时，由 server 根据可信宿主确定的项目根目录，以文件夹名作为 Space 名称，并保存项目路径供 Viewer 展示。领域不补默认值，显式传入时去掉首尾空白后须为 1–24 个 Unicode 码点；云端创建请求体仅传 `space_name`，不传领域或本地项目路径，也不将选填领域视为已在云端登记。

创建后可读取回执中的概览。绑定已有 Space 直接写入本地关联。等待同一次调用的最终回执，创建成功报告完整的 `data.spaceId`；绑定失败但返回 `error.spaceId` 时报告已创建的 ID。超时或结果未知时勿重复创建。

确定解绑目标时使用用户明确提供的完整 ID，或已核验的当前项目本地绑定信息；缺少目标时先执行 `memos space list --scope project`。无绑定时结束，一个绑定时直接使用，多个绑定时仅展示该列表让用户选择。多个解绑目标逐个执行。跨轮选择按原展示序号映射到 ID，用本轮入口重新查询并核对项目目录和目标。解绑按项目目录＋Space ID，移除该目录下各 Agent 对该 Space 的本地关联，其他目录及云端空间和记忆保留。查询身份失效或服务失败时报告实际错误。

## 操作细节

查看账户空间或当前绑定时参照 [discovery.md](references/discovery.md)。创建、绑定和解绑的目标选择、跨轮核对与回执处理参照 [binding.md](references/binding.md)。

用户询问记忆内容时使用 `memos-memory`。用户询问接入和配置时使用 `memos-admin`。
