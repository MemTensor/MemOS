# 项目记忆 Add 本地部署

部署包含 MemOS、项目记忆 PostgreSQL（pgvector）、Redis Streams、Neo4j 社区版和 Qdrant。PostgreSQL 保存原文、Turn 归属、Episode 状态与 Topic。Redis 负责 Add 阶段调度。Neo4j 和 Qdrant 服务于原有记忆视图。Compose 将本机访问端口绑定到 `127.0.0.1`。

## 项目记忆层级

产品层级为 `Space → Project → Memory Collection → Topic`（空间 → 项目 → 记忆集合 → 主题）。一个项目可以拥有多个记忆集合。每个记忆集合独立配置整理指令和领域清单，并作为 Topic 写入、整理和检索的隔离范围。领域用于给集合内的 Topic 分类。

在当前部署的 API 中，`/product/create_space` 创建记忆集合，`space_name` 是集合名称，`space_id` 是集合 ID，`space_ids` 指定目标集合。所属项目由 `project_id` 标识。

## 启动

从仓库根目录运行。准备一份含模型设置的本地配置，`make_env.py` 会按模板生成 `.env`。项目记忆和调度使用 Compose 中的专用服务。

```bash
python3 docker/project-memory/make_env.py --env-file ../env_example

docker build -f docker/Dockerfile -t memos-base:promem .
docker build -f docker/project-memory/Dockerfile -t memos-promem:local .
docker compose -f docker/project-memory/docker-compose.yml up -d --wait
```

本地部署镜像使用 `pip install -e /app --no-deps` 注册 `project_memory` 入口，应用入口为 `memos.api.server_api:app`。单实例也可用 `bash docker/project-memory/start.sh`，它会构建镜像、等待 `/health` 并运行冒烟脚本。`--no-smoke` 只启动服务，`--rebuild` 重建底座镜像。

双实例通过 `replica` profile 启动。两个 API 共享 PostgreSQL、Redis 连接和项目 ID。

```bash
docker compose --profile replica -f docker/project-memory/docker-compose.yml up -d --wait
python3 docker/project-memory/smoke.py \
  --base http://127.0.0.1:8000 --peer http://127.0.0.1:8001
```

单实例冒烟可省略 `--peer`。脚本使用自带的合成轮次和请求内稳定的消息 ID，检查同一次 Add 写两个 Space、开放任务的状态、重复请求与冲突、未知任务查询、明确边界关段及同会话续写。每次运行创建独立的临时 Space，默认通过 API 删除，`--keep` 可保留供检查。`--scenario decision` 或 `--scenario experience` 可指定独立批次的样例类型。

若要在少量样例中验证 Topic 正式提交，可在专用测试环境的 `.env` 设置 `PROJECT_MEMORY_FORMATION_COUNT=1` 并重新启动，随后冒烟时加 `--require-topic`。默认 Formation 在条件满足前允许返回暂存的成功回执。

## Add 耗时与 token 计量

`/product/add` 异步返回只代表已受理。用 `task_id` 查询 `GET /product/scheduler/status`。Episode 仍在积攒 Turn 或整理中时，项目状态为 `in_progress`。任务完成后返回 `completed`，主题 ID 在 `memory_views.project.memory_ids` 中。

耗时与用量不随状态返回，仅供开发与评测：由 `memos.project_memory.add_metrics.task_metrics` 从 `add_episode_events` 读出，字段如下。

| 字段 | 含义 |
| --- | --- |
| `accepted_at` / `closed_at` / `completed_at` | 受理时间，含本次 Turn 的所有 Episode 都关段的时间，以及这些 Episode 都处理完的时间。任一 Episode 未关段或未完成时，后两项为 `null`。 |
| `close_wait_ms` / `processing_ms` / `latency_ms` | 受理到关段、关段到完成、受理到完成。积攒等待由 Episode 策略决定，与后台处理分开统计。 |
| `episodes[]` | 每个 Episode 的 `buffer_ms`（开段到关段）、`queue_ms`（投递到领取）、`run_ms`（阶段执行）、`retry_wait_ms`（重试退避与等锁）和 `other_ms`（关段后的其余间隔）。`stages[]` 逐次列出领取的阶段、次数、下一阶段和错误，阶段结束按租约 token 与领取配对。 |
| `usage` | 本次 Add 分摊到的模型用量，按 `kind`（`chat` / `embedding`）和模型列出 prompt、completion、缓存和推理 token，以及调用数、失败数和无 usage 的调用数。token 按份额分摊；调用不可拆分，计数是所在 Episode 的全部调用，共享同一 Episode 的多次 Add 不能相加。 |

计量规则：

- 每个阶段运行时，OpenAI 兼容聊天适配器和 `universal_api` embedding 适配器记录供应商返回的 `usage`。阶段结束后，运行时把运行时长和用量写入 `add_episode_events` 的 `stage_done` 事件。领取、投递、关段和完成事件与对应的状态变化在同一事务中写入。
- 一个 Episode 可能合并多次 Add 的 Turn，用量按各 Add 的 Turn 输入字符数分摊（`attribution: turn_characters`）。字符数在受理时写入 `turn` 事件，查询状态时不再扫描原文。升级前受理的 Turn 没有该事件，所在 Episode 按 Turn 数平分（`turn_count`）。各计数按最大余数取整，各 Add 份额之和等于 Episode 总量。一次 Add 写入多个记忆集合时，各集合的 Episode 用量相加。
- `usage.complete` 为 `false` 表示账单还不完整，包括这几种情况：处理未完成；有调用未返回 usage（例如不上报的本地模型）；有调用失败（供应商可能已计费但没有返回数量）；某个阶段领取后 worker 中断，没有写入结束事件。
- Formation 会顺带重判其他暂存 Episode，这部分用量计入触发它的 Episode。embedding 缓存命中不调用供应商，记为 0 token 的调用。除 `universal_api` 外的 embedding 后端和聊天后端不上报用量，这些调用记入 `calls_without_usage`。
- 清空记忆集合（`delete_memory` 传 `space_id`）会删除该集合的 Episode，其处理状态和事件随之删除，清空前受理的 Add 不再有项目记忆的状态和计量。升级前已完成的 Episode 没有事件，完成时间取该行的 `updated_at`，并标记 `finished_estimated: true`。
- 事件时间取 API worker 时钟，只有提交完成的事件取数据库时钟。各分量最小取 0，避免两边时钟偏差产生负值。
- `add_episode_events` 每个 Episode 约 6 到 12 行，随 Episode 级联删除，没有单独的保留期。

冒烟脚本按上面的状态规则判断完成，不打印计量。已有部署首次启动新版本时，会创建 Add 自有表 `add_episode_events`，需要对项目记忆 schema 的 CREATE 权限。服务账号没有该权限时，先用有权限的账号启动一次，或由管理员执行 `add_layout.ADD_TABLES` 中的建表语句。

## 配置与数据

| 用途 | 关键配置与默认值 |
| --- | --- |
| 项目身份 | 不通过环境变量配置：`create_space` 必须带 `project_id`（云端由网关鉴权后填入）；项目记忆的 `add` 可不带，按目标记忆集合所属的项目写入，带了则须与集合的项目一致。 |
| 项目数据库 | `PROJECT_MEMORY_POSTGRES_SCHEMA=project_memory`。连接使用存储层的 `PROJECT_DB_HOST`、`PROJECT_DB_PORT`、`PROJECT_DB_USER`、`PROJECT_DB_PASSWORD`、`PROJECT_DB_NAME`，缺少 `PROJECT_DB_HOST` 时服务无法启动。pgvector 镜像没有 zhparser，`PROJECT_DB_TEXT_SEARCH_PARSER=simple`。数据库通过 `127.0.0.1:5433` 从本机访问。 |
| 长度上限 | 默认值在 `src/memos/configs/project_memory_limits.yaml`（主题名 30、摘要 160、描述 800 起每条当前条目加 80 至多 3000、决策与进展 200、经验 400 字）。部署时用 `PROJECT_MEMORY_LIMITS_FILE` 指向自己的 YAML/JSON，或用 `PROJECT_MEMORY_LIMIT_<KEY>` 逐项覆盖；不从请求读取。 |
| Redis Streams | `MEMSCHEDULER_USE_REDIS_QUEUE=true`。`REDIS_*` 和 `MEMSCHEDULER_REDIS_*` 都指向 `redis:6379`。可通过 `docker compose -f docker/project-memory/docker-compose.yml exec redis redis-cli` 从容器内查看。 |
| 模型 | `PROJECT_MEMORY_LLM_*`、`PROJECT_MEMORY_JEV_*`（分组 `PROJECT_MEMORY_JEV_<GROUP>_*`，不配 Jev 则判定回退大模型）和 `PROJECT_MEMORY_EMBEDDER_*`。 |
| Episode | 空闲 900 秒，首轮最长等待 1800 秒，最多 8 轮，体量阈值按 12000 token 估算。 |
| Formation | 代码默认基础条数为 5，兜底间隔为 1800 秒。生成的 `.env` 默认不设置这两项。可分别用 `PROJECT_MEMORY_FORMATION_COUNT` 和 `PROJECT_MEMORY_FORMATION_INTERVAL` 覆盖。已有配置中的 10 和 7200 仍然有效，若要跟随代码默认值，请注释掉这两项并重建容器。 |

本机端口可通过 `MEMOS_LOCAL_HTTP_PORT`、`MEMOS_LOCAL_PEER_HTTP_PORT`、`MEMOS_LOCAL_POSTGRES_PORT`、`MEMOS_LOCAL_NEO4J_HTTP_PORT`、`MEMOS_LOCAL_NEO4J_BOLT_PORT`、`MEMOS_LOCAL_QDRANT_PORT` 配置。若要同时运行两套部署，为第二套指定独立的 Compose 项目名、`MEMOS_LOCAL_CONTAINER_PREFIX` 和本机端口。使用其他环境配置文件时，将 `MEMOS_LOCAL_ENV_FILE` 设为绝对路径，并把同一路径传给 `docker compose --env-file`。

### Formation 何时尝试整理 Topic

后台默认每 60 秒扫描一次。新集合的第一条 Episode 完成 S4 并进入暂存后，下一次扫描就尝试整理。整理时仍会核验证据，可以新建 Topic、归入已有 Topic 或继续暂存。

默认配置下，首次阈值为 1，之后按已提交轮次逐步放宽上限，第 2 轮为 3，第 3 轮为 4，第 4 轮为 5，此后每轮增加 1，最多为 10。实际阈值取当轮上限与下表目标值中的较小值。持续以每 30 分钟 5 条的速度使用时，阈值依次为 1、3、4、5，之后保持 5。

| 同一集合过去 30 分钟创建的 Episode 数 | 触发整理所需的新增暂存数 |
| --- | --- |
| 0–3 | 3 |
| 4–6 | 5 |
| 7–8 | 6 |
| 9–10 | 7 |
| 11–12 | 8 |
| 13–14 | 9 |
| 15 及以上 | 10 |

用量以集合中 Episode 的创建时间为准，包含已归入 Topic 的 Episode。每条只计一次，重试不重复计数，整理完成也不会重置这 30 分钟的统计。触发时只比较本轮新增暂存数。例如过去 30 分钟创建了 5 条，其中 2 条直接归入了已有 Topic，剩下 3 条暂存，数量还差 2 条才触发。

时间兜底独立生效。有暂存内容且距上次整理满 30 分钟，即使没有新增也可以重试。等待不会逐步调低基础阈值。模型失败时仍遵循退避和重试限制。手动 flush 跳过阈值检查，提交后同样推进轮次。

在 `Formation scan` 日志中，`recent` 表示过去 30 分钟的用量，`new` 表示本轮新增暂存数，`base` 和 `threshold` 分别表示配置的基础值和当轮实际阈值。`reason` 为 `count` 或 `interval` 表示达到触发条件，等待中的 `wait` 只在 DEBUG 记录。

### 保留与迁移数据

保留旧版项目记忆数据时，请按迁移流程指定旧库、项目映射与归档位置。直接启动新版会使用新的关系表。停止服务保留 PostgreSQL 和 Redis 等命名卷。

```bash
docker compose --profile replica -f docker/project-memory/docker-compose.yml ps
docker compose --profile replica -f docker/project-memory/docker-compose.yml logs -f memos memos-peer
docker compose --profile replica -f docker/project-memory/docker-compose.yml down
```

### 导入历史项目记忆

停止旧写入，排空已受理的旧任务并备份源库。为历史记忆集合准备一份 JSON 对照表，键为旧集合 ID，值为可信项目 ID。先在隔离的目标 schema 验证报告。

```bash
python -m memos.project_memory.add_legacy_migrate \
  --legacy-sqlite /path/to/backup.sqlite \
  --mapping /path/to/spaces.json --project-id local-project
```

PostgreSQL 源库使用 `--legacy-postgres-env LEGACY_DATABASE_DSN --source-schema project_memory`。运行前通过环境变量配置目标库和隔离 schema。确认预检后，在同一命令追加 `--apply --archive /path/to/history.json`。归档包含会话内容和回执，仅保存在具备访问控制的本机路径；服务不加载它，旧任务的状态不再通过 get/status 提供。

对账报告包含迁入对象、归档例外与源数据摘要。保留旧库备份用于回查。清空迁入的记忆集合后，它的历史例外也受清空围栏约束。
