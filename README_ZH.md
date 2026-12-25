<div align="center">
  <h1 align="center">
    <a href="https://memos.openmem.net/">
      <img src="https://statics.memtensor.com.cn/logo/memos_color_m.png" alt="MemOS Logo" width="48"/>
    </a>&nbsp;
    MemOS 3.0
  </h1>

  <p align="center">
    <a href="https://memos-docs.openmem.net/home/overview/"><img src="https://img.shields.io/badge/Docs-Get--Start-002FA7?labelColor=gray&style=for-the-badge&logo=googledocs&logoColor=white" alt="Docs"></a>
    <a href="https://arxiv.org/abs/2507.03724"><img src="https://img.shields.io/badge/ArXiv-2507.03724-B31B1B?labelColor=gray&style=for-the-badge&logo=arxiv&logoColor=white" alt="ArXiv"></a>
    <a href="https://x.com/MemOS_dev"><img src="https://img.shields.io/badge/Follow-MemOS-000000?labelColor=gray&style=for-the-badge&logo=x&logoColor=white" alt="X"></a>
    <a href="https://discord.gg/Txbx3gebZR"><img src="https://img.shields.io/badge/dynamic/json?url=https%3A%2F%2Fdiscord.com%2Fapi%2Fv10%2Finvites%2FTxbx3gebZR%3Fwith_counts%3Dtrue&query=%24.approximate_presence_count&suffix=%20online&label=Discord&color=404EED&labelColor=gray&style=for-the-badge&logo=discord&logoColor=white" alt="Discord"></a>
    <br>
    <a href="https://github.com/IAAR-Shanghai/Awesome-AI-Memory"><img src="https://img.shields.io/badge/Resources-Awesome--AI--Memory-8A2BE2?labelColor=gray&style=for-the-badge&logo=awesomelists&logoColor=white" alt="Resources"></a>
  </p>

  <p align="center">
    <strong>From Individual Intelligence to Collective Evolution.</strong><br/>
    <strong>从个体智能到集体进化。</strong>
  </p>

  <p align="center">
    <a href="README.md">English</a> | <strong>中文</strong>
  </p>
</div>


<div align="center">
  <img width="1660" alt="MemOS 3.0 项目记忆，两位工程师和各自的 AI 助手通过共享笔记接续设计，从折纸草图到会飞的机械鸟" src="./assets/readme/memos-project-memory.png" />
</div>

> [!TIP]
> **MemOS 3.0 新增项目记忆（Project Memory）**
>
> 你在 Claude Code 里验证过的方案，同事用 Codex 接手时也能查到。把两个 Agent 绑定到同一个项目空间，就可以在授权范围内共享项目进展、决策和经验。
>
> [了解项目记忆](#project-memory-overview) · [接入项目记忆插件](#project-memory) · [OpenClaw、Hermes 与 DeepSeek Harness 插件](#memos-plugin)

---

## 👾 MemOS：面向 LLM 与 AI Agent 的记忆操作系统

**MemOS** 是面向大语言模型和 AI Agent 的开源记忆操作系统，提供统一的长期记忆存储、检索和管理接口。它可以记住用户偏好和历史对话，检索知识库中的文档与图像，也可以记录 Agent 调用工具的过程，供后续任务复用。

### 核心特性

- **统一记忆 API** 支持记忆的增、删、改、查。以图结构组织的记忆可以查看和编辑。
- **多模态记忆** 支持文本、图像和工具调用轨迹，可结合用户画像和偏好进行检索。
- **多 Cube 知识库管理** 支持将多个知识库组合为可复用的 MemCube，按用户、项目和 Agent 隔离数据或授权共享。
- **MemScheduler 异步写入** 在后台处理记忆提取和更新，减少高并发场景下的请求等待时间。
- **记忆反馈与修正** 允许用户用自然语言纠正、补充或替换已有记忆。
- **[项目记忆](#project-memory-overview)**（3.0 新增）让团队成员和不同的 Agent 共享项目进展、决策和实践经验。

<a id="project-memory-overview"></a>

## 🧠 项目记忆（Project Memory）

**项目记忆是团队成员和 AI Agent 围绕同一个项目共同积累的长期记忆。** 它随项目推进持续更新，记录团队做到了哪一步、为什么做出某项决定，以及哪些方法在什么条件下有效。

成员将各自的 Agent 绑定到同一个项目空间（Space）后，MemOS 从写入空间的会话和工具调用记录中提取**工作进展、项目决策和实践经验**，按主题（Topic）整理，保留每条记忆的来源。团队成员及其 Agent 可以在权限范围内检索与当前任务相关的内容。

### 项目记忆的优势

- **减少交接成本。** 换人接手、切换 Agent 或开启新会话时，可以直接查到已有进展和待解决的问题，不必逐一找人确认背景。
- **避免沿用过期决策。** MemOS 区分当前生效的决定、已被替代的版本和未决异议。需求发生变化时，可以追溯修改原因，核对哪些条件仍然适用。
- **减少重复试错。** 项目记忆区分已经验证的方法、尚待验证的方案和失败的尝试。遇到相似任务时，Agent 可以参考以往的执行结果，判断哪些做法值得复用。
- **让不同成员的发现相互启发。** 即使两位成员从未参与同一场讨论，Agent 也能在处理新任务时找到双方的研究结果，结合各自的发现提出新方案。团队验证后，可以将结果写回项目记忆。

[接入项目记忆插件](#project-memory) · [查看决策如何更新和保留历史](./src/memos/project_memory/DECISION_STATUS.md) · [自部署项目记忆服务](./docker/project-memory/README.md)

## 📰 News

- **MemOS 3.0** · [项目记忆插件](#project-memory)支持 Claude Code、Codex CLI 等客户端。可在查看器中浏览同一主题下的决策、经验和时间线。

- **2026-08-17** · 🐋 **MemOS 完成 DeepSeek Harness 接入**
  MemOS 现已通过本地插件与云插件，为 **DeepSeek Harness** 提供长期记忆能力：任务开始前自动召回相关上下文，回合成功结束后持续沉淀新的经验，无需修改 DSH 核心。

- **2026-07-02** · 🏆 **MemOS 在 Agent 与用户记忆榜单上全面领先**
  在 MemOS 的加持下，**OpenClaw** 在五个 Agent 任务上的平均任务完成率从 **36.63% 提升到 50.87%**。MemOS 在 **LoCoMo** 取得 **88.83**、**LongMemEval** 取得 **89.20**，并在 **OmniMemEval**（覆盖 14 款商业记忆产品、十个数据集的统一评测）中领先。

- **2026-05-09** · 🧠 **memos-local-plugin 2.0**
  **Hermes Agent** 与 **OpenClaw** 官方本地记忆插件。单一核心驱动自演化记忆：L1 轨迹、L2 策略、L3 世界模型与结晶化 Skill，本地优先存储 + 反馈驱动检索。

- **2026-04-10** · 👧🏻 **MemOS Hermes Agent 本地插件**
  官方 Hermes Agent 记忆插件发布：混合检索（FTS5 + 向量）、智能去重、分层技能演化、多 Agent 协作。100% 本地，零云依赖。

- **2026-03-08** · 🦞 **MemOS OpenClaw 插件——云端与本地**
  官方 OpenClaw 记忆插件发布。**云插件**：托管记忆服务，token 用量降低 72%，支持多 Agent 记忆共享（[MemOS-Cloud-OpenClaw-Plugin](https://github.com/MemTensor/MemOS-Cloud-OpenClaw-Plugin)）。**本地插件**（`v1.0.0`）：100% 端侧记忆，持久化 SQLite，混合检索（FTS5 + 向量），任务摘要与技能演化，多 Agent 协作，配套完整记忆查看器面板。



## 📊 性能表现

以下是 MemOS 2.0 在 5 个用户记忆榜单和 5 个 Agent 任务上的评测结果。项目记忆未纳入这组评测。


| 榜单              | 分数    |
| --------------- | ----- |
| LoCoMo          | 88.83 |
| LongMemEval     | 89.20 |
| PersonaMem v2   | 40.58 |
| HaluMem         | 80.91 |
| BEAM-10M        | 56.75 |
| GDPVal          | 62.07 |
| LiveCodeBench   | 64.96 |
| OmniMath        | 61.00 |
| SWE-Bench       | 38.46 |
| BrowseComp-Plus | 23.85 |


评测框架 [OmniMemEval](https://github.com/MemTensor/OmniMemEval) · [评测指南](./docs/cn/open_source/evaluation/overview.md)

## 🎯 MemOS 适用于

- **AI 助手**可以跨会话保留上下文，接着处理上次未完成的任务。
- **客服系统**可以结合历史工单、用户信息和知识库回答问题。
- **个性化 Agent** 可以记住用户偏好，并根据后续反馈更新。
- **多 Agent 协作**时，可以按任务共享记忆，或为各个 Agent 保留独立的记忆空间。
- **团队开发**中，成员可以查阅同事做过的实验、采用的方案和已知问题。

## 🚀 快速开始

| 使用方式 | 适用场景 | 启动方式 | 数据存放 |
| --- | --- | --- | --- |
| Cloud API | 给自己的应用接入托管记忆服务 | 申请 API Key | MemOS Cloud |
| 本地部署 | 在自己的服务器上运行 MemOS | Docker Compose，使用 Neo4j 和 Qdrant | 你的服务器 |
| [MemOS 云插件](#memos-plugin) | 为 OpenClaw 或 DeepSeek Harness 接入云端记忆 | 在 Agent 中安装插件 | MemOS Cloud |
| [本地插件](#local-plugin) | 为 DeepSeek Harness、Hermes 或 OpenClaw 接入本地记忆 | 运行安装脚本 | 本机 SQLite |
| [项目记忆插件](#project-memory) | 在 Claude Code、Codex 等 Agent 中共享项目记录 | 安装插件并绑定项目空间 | 本机采集，项目记忆保存在绑定的服务端空间 |

### ☁️ 使用 Cloud API（托管）

想通过全托管服务给应用加记忆——无需自建任何基础设施。

**1. 申请 API Key：**

- 在 [MemOS 控制台](https://memos-dashboard.openmem.net/cn/quickstart/?source=landing) 注册。
- 进入 **API Keys** 复制你的 Key（以 `mpg-` 开头），请妥善保存在服务端。

**2. 写入与检索记忆：**

```python
import requests

API_KEY = "mpg-..."                  # 请保存在服务端
base = "https://memos.memtensor.cn/api/openmem/v1"
headers = {"Authorization": f"Token {API_KEY}", "Content-Type": "application/json"}

# 1. 写入一条记忆
requests.post(f"{base}/add/message", headers=headers, json={
    "user_id": "alice",
    "conversation_id": "conv_001",
    "messages": [{"role": "user", "content": "I like strawberry"}],
})

# 2. 检索记忆
res = requests.post(f"{base}/search/memory", headers=headers, json={
    "query": "What do I like?",
    "user_id": "alice",
})
print(res.json())
```

**下一步：**

- [MemOS Cloud 快速开始](https://memos-docs.openmem.net/memos_cloud/quick_start/)——几分钟内接入 MemOS Cloud 并启用记忆。
- [MemOS Cloud 平台](https://memos.openmem.net/?from=/quickstart/)——探索云端控制台、功能与工作流。

### 🖥️ 本地部署 MemOS 服务

想把 MemOS 作为 REST 服务跑在自己的机器或集群上。

**方式 A — Docker（推荐）：**

```bash
git clone https://github.com/MemTensor/MemOS.git
cd MemOS
cp docker/.env.example .env          # 在 .env 中填入你的 API key
cd docker
docker compose up                    # 启动 MemOS API + Neo4j + Qdrant
```

API 服务地址：`http://localhost:8000`。

**方式 B — 用 uvicorn 启动（不用 Docker）：**

```bash
git clone https://github.com/MemTensor/MemOS.git
cd MemOS
cp docker/.env.example .env          # 在 .env 中填入你的 API key
# 确保 Neo4j 和 Qdrant 已启动，然后：
cd src
uvicorn memos.api.server_api:app --host 0.0.0.0 --port 8000 --workers 1
```

所有配置项（LLM、embedder、向量库、图库、调度器）见 [docker/.env.example](./docker/.env.example) 和 [REST API 部署指南](https://memos-docs.openmem.net/open_source/getting_started/rest_api_server/)。如需自部署项目记忆，请使用[项目记忆专用配置](./docker/project-memory/README.md)。

**试用 API：**

```python
import requests, json

headers = {"Content-Type": "application/json"}
base = "http://localhost:8000/product"

# 1. 创建记忆 cube
requests.post(f"{base}/create_cube", headers=headers, data=json.dumps({
    "cube_name": "Alice's memory",
    "owner_id": "alice",
    "cube_id": "alice_cube",
}))

# 2. 写入一条记忆
requests.post(f"{base}/add", headers=headers, data=json.dumps({
    "user_id": "alice",
    "writable_cube_ids": ["alice_cube"],
    "messages": [{"role": "user", "content": "I like strawberry"}],
    "async_mode": "sync",
}))

# 3. 检索记忆
res = requests.post(f"{base}/search", headers=headers, data=json.dumps({
    "query": "What do I like?",
    "user_id": "alice",
    "readable_cube_ids": ["alice_cube"],
}))
print(res.json())
```



<a id="memos-plugin"></a>

### 🧠 MemOS 插件：为你的 AI agent 提供持久记忆 ✨

| 插件 | 核心特性 | 资源 |
| --- | --- | --- |
| [MemOS 云插件](./apps/MemOS-Cloud-OpenClaw-Plugin/README_ZH.md) | 对话前从云端召回记忆，结束后写回新消息 | [MemOS 控制台](https://memos-dashboard.openmem.net/login/) · [完整教程](https://memos-docs.openmem.net/openclaw/guide#_4-update-plugin) |
| [memos-local-plugin 2.0](./apps/memos-local-plugin/README.md) | 本地存储、混合检索、技能演化和记忆查看器 | [官网](https://memos-claw.openmem.net/) · [文档](https://memos-docs.openmem.net/cn/openclaw/local_plugin) · [NPM](https://www.npmjs.com/package/@memtensor/memos-local-plugin) |
| [项目记忆插件](./apps/memos-project-memory-plugin/README.md) | 按项目共享决策、进展和经验，支持查询来源 | [接入说明](#project-memory) · [决策历史](./src/memos/project_memory/DECISION_STATUS.md) |

#### 1. MemOS 云插件

使用 OpenClaw 或 DeepSeek Harness，想通过 MemOS Cloud 获得持久记忆——无需自建基础设施。

- **仓库：** [MemTensor/MemOS ·](https://github.com/MemTensor/MemOS/tree/main/apps/MemOS-Cloud-OpenClaw-Plugin) `apps/MemOS-Cloud-OpenClaw-Plugin`
- **NPM：** `[@memtensor/memos-cloud-openclaw-plugin](https://www.npmjs.com/package/@memtensor/memos-cloud-openclaw-plugin)`
- **控制台：** [https://memos-dashboard.openmem.net/](https://memos-dashboard.openmem.net/)
- **教程：** [https://memos-docs.openmem.net/openclaw/guide](https://memos-docs.openmem.net/openclaw/guide)

安装：

```bash
openclaw plugins install @memtensor/memos-cloud-openclaw-plugin@latest
openclaw gateway restart
```

插件在每次 agent 运行前从 MemOS Cloud 召回记忆，运行结束后把新消息写回。

##### DeepSeek Harness

通过 DSH 原生插件机制为 DeepSeek Harness 接入 MemOS Cloud。每次用户请求的第一个模型步骤开始前，插件会自动召回相关云端记忆；当前回合成功结束后，再把新的用户与助手消息写回 MemOS Cloud。

1. 在 [MemOS 控制台创建 API Key](https://memos-dashboard.openmem.net/cn/apikeys/)。
2. 将云插件安装到 DSH 默认的 `web` profile：

   ```bash
   npx @deepseek-ai/dsh plugin --profile web add @memtensor/memos-cloud-dsh-plugin@latest
   ```

3. 在 `~/.dsh/.credentials.yaml` 中写入 API Key：

   ```yaml
   MEMOS_API_KEY: mpg-your-key
   ```

4. 在 `~/.dsh/settings.yaml` 中加入最小配置：

   ```yaml
   memos-cloud:
     apiKeyEnv: MEMOS_API_KEY
   ```

5. 重启 DSH Web profile：

   ```bash
   npx @deepseek-ai/dsh web
   ```

云插件采用 Fail-open 机制：MemOS Cloud 临时不可用时，不会中断当前 DSH 任务。

<a id="local-plugin"></a>

#### 2. 本地插件（OpenClaw、Hermes 与 DeepSeek Harness）

使用 DeepSeek Harness、Hermes Agent 或 OpenClaw，想要 100% 端侧记忆——数据不离开本机。

- **仓库：** [MemTensor/MemOS ·](https://github.com/MemTensor/MemOS/tree/main/apps/memos-local-plugin) `apps/memos-local-plugin`
- **NPM：** `[@memtensor/memos-local-plugin](https://www.npmjs.com/package/@memtensor/memos-local-plugin)`
- **文档：** [https://memos-docs.openmem.net/cn/openclaw/local_plugin](https://memos-docs.openmem.net/cn/openclaw/local_plugin)
- **DeepSeek Harness：** [接入说明](./apps/memos-local-plugin/adapters/deepseek-harness/README.md)
- **查看器面板：** 见 `apps/memos-local-plugin/viewer/`

接入 DeepSeek Harness（macOS / Linux）：

```bash
curl -fsSL https://raw.githubusercontent.com/MemTensor/MemOS/main/apps/memos-local-plugin/install.sh | bash -s -- --agent dsh --profile web
```

安装 OpenClaw 或 Hermes（macOS / Linux）：

```bash
curl -fsSL https://raw.githubusercontent.com/MemTensor/MemOS/main/apps/memos-local-plugin/install.sh | bash
```

安装（Windows PowerShell）：

```powershell
irm https://raw.githubusercontent.com/MemTensor/MemOS/main/apps/memos-local-plugin/install.ps1 -OutFile "$env:TEMP\memos-install.ps1"; powershell -ExecutionPolicy Bypass -File "$env:TEMP\memos-install.ps1"
```

需先安装 Node.js，且已安装 DeepSeek Harness、OpenClaw 或 Hermes。安装器会将 MemOS 部署到所选 Agent 运行时：DeepSeek Harness 以独立 DSH bundle 方式接入；OpenClaw 与 Hermes 则在各自的 Agent 主目录中写入初始 `config.yaml`。

特性：混合检索（FTS5 + 向量）、智能去重、分层技能演化（L1 轨迹 / L2 策略 / L3 世界模型）、多 agent 协作、本地优先 SQLite 存储。

<a id="project-memory"></a>

#### 3. 项目记忆插件（Claude Code、Codex CLI 等）

安装前准备好 Node.js 24.12.0 或更高版本、npm、支持项目记忆的服务地址和 API Key。

> [!IMPORTANT]
> 部署时会自动接入检测到的默认 Agent，并在本机采集会话轨迹。配置云连接后，对话、工具参数和执行结果可能自动上传。新增绑定默认补传最近 7 天内最多 1,000 轮完整对话。请先确认[采集和上传范围](./apps/memos-project-memory-plugin/README.md#数据与隐私)。

在 `project-memory` 分支的仓库根目录运行以下命令。

```bash
cd apps/memos-project-memory-plugin
npm ci
npm run deploy
npm run viewer
```

1. 在查看器的「Agent 接入」中检查客户端和授权状态，移除不需要的接入。
2. 在「设置」中先调整「自动历史上传」范围，再配置「云连接」。
3. 在「项目与空间」中选择 Agent 和本地项目，新建或绑定已有 Space。不同 Agent 需要分别绑定，即使它们使用同一个目录。
4. 重新加载 Agent，在项目目录里开启新会话。写入的内容会在后台整理，可以在「记忆列表」中查看结果。

[支持的客户端与完整配置](./apps/memos-project-memory-plugin/README.md) · [项目记忆服务部署](./docker/project-memory/README.md)

## 🤝 社区

- **GitHub Issues：** [https://github.com/MemTensor/MemOS/issues](https://github.com/MemTensor/MemOS/issues)
- **GitHub Discussions：** [https://github.com/MemTensor/MemOS/discussions](https://github.com/MemTensor/MemOS/discussions)
- **Discord：** [https://discord.gg/Txbx3gebZR](https://discord.gg/Txbx3gebZR)
- **微信：** 扫码加入微信群。

<div align="center">
  <img src="https://statics.memtensor.com.cn/memos/qr-code.png" alt="QR Code" width="300" />
</div>



## 📚 引用

如果在研究中使用 MemOS，请引用：

```bibtex
@article{li2025memos_long,
  title={MemOS: A Memory OS for AI System},
  author={Li, Zhiyu and Song, Shichao and Xi, Chenyang and Wang, Hanyu and Tang, Chen and Niu, Simin and Chen, Ding and Yang, Jiawei and Li, Chunyu and Yu, Qingchen and Zhao, Jihao and Wang, Yezhaohui and Liu, Peng and Lin, Zehao and Wang, Pengyuan and Huo, Jiahao and Chen, Tianyi and Chen, Kai and Li, Kehang and Tao, Zhen and Ren, Junpeng and Lai, Huayi and Wu, Hao and Tang, Bo and Wang, Zhenren and Fan, Zhaoxin and Zhang, Ningyu and Zhang, Linfeng and Yan, Junchi and Yang, Mingchuan and Xu, Tong and Xu, Wei and Chen, Huajun and Wang, Haofeng and Yang, Hongkang and Zhang, Wentao and Xu, Zhi-Qin John and Chen, Siheng and Xiong, Feiyu},
  journal={arXiv preprint arXiv:2507.03724},
  year={2025},
  url={https://arxiv.org/abs/2507.03724}
}

@article{li2025memos_short,
  title={MemOS: An Operating System for Memory-Augmented Generation (MAG) in Large Language Models},
  author={Li, Zhiyu and Song, Shichao and Wang, Hanyu and Niu, Simin and Chen, Ding and Yang, Jiawei and Xi, Chenyang and Lai, Huayi and Zhao, Jihao and Wang, Yezhaohui and others},
  journal={arXiv preprint arXiv:2505.22101},
  year={2025},
  url={https://arxiv.org/abs/2505.22101}
}
```



## ⚖️ 许可证

MemOS 基于 [Apache 2.0 许可证](./LICENSE) 开源。
