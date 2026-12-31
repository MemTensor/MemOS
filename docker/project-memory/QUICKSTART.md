# 项目记忆远程联调

在远程 MemOS 服务 `http://120.55.166.77:9801` 跑通 **创建 Space → Add → 查状态 → 获取 Topic → Search → 基于命中回答**。示例使用合成的蓝莓构建数据。验收时核对报告保留 14 天、索引路径 `artifacts/blueberry/reports.json`，以及来源 Topic ID。 [服务接口文档](http://120.55.166.77:9801/docs)

## 准备

- 命令需要 Bash、curl 和 jq。直连该服务时，创建 Space 必须提供测试用 `project_id`。经业务网关接入时，使用网关授权后的项目 ID。本文使用独立的测试项目和新建的 Space。
- Postman 或 Apifox 可按下表发请求，POST 请求使用 `Content-Type: application/json`。

## 接口顺序

| 步骤 | 请求 | 验收 |
| --- | --- | --- |
| 创建 Space | `POST /product/create_space`，传 `project_id`、`space_name` 和 `domains: [{"name":"构建发布"}]` | 取 `data.space_id`。Space 至少要有一个已登记的 Domain。 |
| 写入决策 | `POST /product/add`，传 `user_id`、`project_id`、`allow_memory_view: ["project"]`、`space_ids` 和 `messages` | 取 `data[0].task_id`。快速验证同时省略 `conversation_id` 和 `session_id`，以独立会话段投递后台。`task_id` 由服务生成。 |
| 查处理状态 | `GET /product/scheduler/status?user_id=…&task_id=…` | 使用 Add 时的 `user_id`。看 `data[0].status` 为 `completed`，且 `data[0].memory_views.project.open_episode_messages` 为 0。该部署不返回 `metrics`。`memory_ids` 有值时可用于定位 Topic。 |
| 列出并获取 Topic | `POST /product/get_memory` 传 `{"space_id":"<SPACE_ID>"}`，再 `GET /product/get_memory/<TOPIC_ID>?space_id=<SPACE_ID>` | 两个响应的 `data.topic_detail_list` 都应包含该 Topic。核对 `id`、`space_id` 和 `decisions[].content`。 |
| 检索 | `POST /product/search`，传 `include_memory_view: ["project"]`、同一 `space_ids` 和问题 | 从 `data.topic_detail_list` 取命中 Topic 的当前决策 `decisions[].content`。 |
| 回答 | `POST /product/chat/complete`，将问题与 Search 命中的决策一起放进 `query`，显式传 `add_message_on_answer: false` | 读 `data.response`，核对两项事实和来源 Topic ID。 |

## 复制运行

设置远程地址、测试项目 ID 和调用方标识。

```bash
export MEMOS_BASE_URL='http://120.55.166.77:9801'
export MEMOS_PROJECT_ID='promem-qa-你的名字'
export MEMOS_USER_ID='promem-qa-你的名字'
```

命令会在同一个新 Space 顺序写入至多 10 个独立会话段，每次等待上一笔处理结束，看到包含目标决策的 Topic 后即停止写入。远程实测中，前几段处理完成时列表仍为空，第 10 段处理结束后才出现 Topic。每笔默认等待至多 240 秒，可通过 `MEMOS_WAIT_SECONDS` 调整。Search 命中后，将当前决策和问题显式交给同一服务的 `chat/complete`，并关闭回答后的记忆写入。

```bash
bash <<'BASH'
set -euo pipefail
base=${MEMOS_BASE_URL:?请先设置 MEMOS_BASE_URL}
base=${base%/}
project_id=${MEMOS_PROJECT_ID:?请先设置 MEMOS_PROJECT_ID}
user_id=${MEMOS_USER_ID:-$project_id}

request() {
  local method=$1 path=$2 response
  shift 2
  response=$(curl -sS --max-time 30 -H 'Content-Type: application/json' \
    -X "$method" "$base$path" "$@") || return 1
  if ! jq -e '.code == 200' >/dev/null <<<"$response"; then
    printf '请求失败 %s %s\n%s\n' "$method" "$path" "$response" >&2
    return 1
  fi
  printf '%s\n' "$response"
}

# 1. 新建 Space 并登记 Domain
space=$(request POST /product/create_space --data "$(jq -nc \
  --arg project "$project_id" --arg name "项目记忆远程联调-$(date +%Y%m%d-%H%M%S)-$$" \
  '{project_id:$project, space_name:$name, domains:[{name:"构建发布"}]}')")
space_id=$(jq -er '.data.space_id | strings | select(length > 0)' <<<"$space")
printf 'SPACE_ID=%s\n' "$space_id"

# 2. 写入独立会话段，每笔处理结束后从 Space 列表找 Topic
rules=(
  '索引项记录构建号、报告链接和生成时间。'
  '归档任务在每次构建成功后写入索引。'
  '清理任务每天检查过期报告并同步移除对应索引项。'
  '索引更新先写临时文件，再原子替换。'
  '归档任务失败时保留最后一份可用索引。'
  '同一个构建号只保留一条最新的有效索引。'
  '报告下载失败时由归档任务发告警并保留原报告。'
  '索引保留生成时间，统一使用 UTC。'
  '清理任务先执行预检，核对报告和索引的一致性。'
  '每次发布复核报告的下载链接和索引路径。'
)
decision='蓝莓构建的验证报告保留 14 天，索引写入 artifacts/blueberry/reports.json。'
space_body=$(jq -nc --arg space "$space_id" '{space_id:$space}')
topic_id=''
episode=0
for rule in "${rules[@]}"; do
  episode=$((episode + 1))
  add=$(request POST /product/add --data "$(jq -nc \
    --arg project "$project_id" --arg user "$user_id" --arg space "$space_id" \
    --arg decision "$decision" --arg rule "$rule" '{
      project_id:$project, user_id:$user, allow_memory_view:["project"], space_ids:[$space],
      domains:["构建发布"], async_mode:"async",
      messages:[
        {role:"user",content:("我作为蓝莓构建发布负责人，正式批准验证报告归档规则。" + $decision + "同时决定：" + $rule + "这些规则已经通过联调并从本次发布开始执行。")},
        {role:"assistant",content:("收到并确认。" + $decision + $rule + "已在构建流水线完成验证。")}
      ]
    }')")
  task_id=$(jq -er '.data[] | select(.memory_view == "project") | .task_id' <<<"$add")
  printf 'EPISODE=%s TASK_ID=%s\n' "$episode" "$task_id"

  deadline=$((SECONDS + ${MEMOS_WAIT_SECONDS:-240}))
  while true; do
    task=$(request GET /product/scheduler/status --get \
      --data-urlencode "user_id=$user_id" --data-urlencode "task_id=$task_id" | jq -ce '.data[0]')
    state=$(jq -er '.status' <<<"$task")
    if [[ $state == failed ]]; then
      jq '.memory_views.project' <<<"$task" >&2
      exit 1
    fi
    if jq -e '.status == "completed" and .memory_views.project.open_episode_messages == 0' \
      >/dev/null <<<"$task"; then
      break
    fi
    if (( SECONDS >= deadline )); then
      printf '等待任务超时 %s\n' "$task" >&2
      exit 1
    fi
    sleep 3
  done

  listed=$(request POST /product/get_memory --data "$space_body")
  printf 'TOPIC_TOTAL=%s\n' "$(jq -er '.data.total' <<<"$listed")"
  topic_id=$(jq -r --arg space "$space_id" '
    [.data.topic_detail_list[]? | select(.space_id == $space) |
      select(any(.decisions[]?; (.content | contains("artifacts/blueberry/reports.json")))) | .id][0] // ""
  ' <<<"$listed")
  if [[ -n $topic_id ]]; then
    break
  fi
done
if [[ -z $topic_id ]]; then
  printf '该 Space 中还没有目标 Topic。最后一笔状态 %s\n' "$task" >&2
  exit 1
fi

# 3. 按 Topic ID 和 Space ID 获取详情
printf 'TOPIC_ID=%s\n' "$topic_id"
detail=$(request GET "/product/get_memory/$topic_id" --get --data-urlencode "space_id=$space_id")
jq -ce --arg id "$topic_id" --arg space "$space_id" '
  .data.topic_detail_list[] | select(.id == $id and .space_id == $space) |
  {id, space_id, topic_name, decisions: [.decisions[].content]}
' <<<"$detail"

# 4. 用问题检索，只拿命中 Topic 的当前决策作答
question='蓝莓构建的验证报告保留多少天，索引写在哪里？'
search=$(request POST /product/search --data "$(jq -nc \
  --arg user "$user_id" --arg space "$space_id" --arg question "$question" '{
    user_id:$user, include_memory_view:["project"], space_ids:[$space],
    query:$question, project_result_format:"topic", project_item_types:["decision"]
  }')")
if ! evidence=$(jq -ce --arg id "$topic_id" --arg space "$space_id" '
  .data.topic_detail_list[]? | select(.id == $id and .space_id == $space) |
  {topic_id: .id, decisions: [.decisions[]? | {id,content}]} |
  select(.decisions | length > 0)
' <<<"$search"); then
  printf 'Search 没有命中预期 Topic 的决策。\n%s\n' "$search" >&2
  exit 1
fi
printf 'SEARCH_EVIDENCE=%s\n' "$evidence"

payload=$(jq -nc --arg user "$user_id" --arg question "$question" \
  --argjson evidence "$evidence" '{
    user_id:$user, add_message_on_answer:false, include_preference:false,
    system_prompt:"只用请求中提供的 Search 证据回答问题，用中文回答并注明 Topic ID。证据不足时说证据不足。",
    query:({question:$question,evidence:$evidence}|tojson)
  }')
result=$(curl -fsS --max-time 90 "$base/product/chat/complete" \
  -H 'Content-Type: application/json' --data "$payload")
answer=$(jq -er '.data.response | strings | select(length > 0)' <<<"$result")

printf '问题 %s\n回答 %s\n来源 Topic %s\n' "$question" "$answer" "$topic_id"
grep -Eq '(^|[^0-9])14[[:space:]]*天' <<<"$answer"
grep -Fq 'artifacts/blueberry/reports.json' <<<"$answer"
grep -Fq "$topic_id" <<<"$answer"
printf 'PASS 创建 Space、写入、获取 Topic、Search 和回答\n'
BASH
```

## 验证会话攒批与排查

- 要看同一会话如何积攒消息，在 Add 请求体中加唯一的 `conversation_id`。同一 Space 和会话上的后续轮次复用该 ID。`session_id` 是兼容字段，传任意一个有效会话 ID 都会进入会话流程。
- 要当场结束该 Episode，先查任务确认 `open_episode_messages > 0`，再用同一 `project_id`、`user_id`、`space_ids` 和 `conversation_id` 发一笔 Add，将 `messages` 换成 `[{"role":"user","content":"到此为止。"},{"role":"assistant","content":"收到。"}]`。接着轮询第一笔 Add。攒批时 `status` 也可能显示 `completed`，要同时看 `open_episode_messages`。
- 处理结束且 `memory_ids` 为空时，用 Topic 列表核对 Space 是否已有结果。该部署的状态接口无法区分整理后暂存和无有效内容。若任务 `failed`，查看 `memory_views.project.error`。反馈时附上 `project_id`、`space_id`、`task_id` 和状态响应。
- 如果轮询超时，先用已打印的 `TASK_ID` 查该笔任务，继续确认同一 Space 的 Topic 列表。
- 若 Get 有 Topic 而 Search 搜不到，先核对 `space_ids`、`include_memory_view` 和问题。需要区分接线和相关度门槛时，可在测试请求中临时加 `"relativity": 0`。
- 脚本会保留新建的测试 Space 供回查。测试结束后可对本次打印的 `SPACE_ID` 调用 `POST /product/delete_space`，请求体为 `{"space_id":"<SPACE_ID>"}`。

## 实测记录

2026-11-24 在 `http://120.55.166.77:9801` 通过 HTTP 实测。测试 Space ID 为 `01d1786d-42db-4715-b362-b603edf35113`。

- 创建 Space 成功，`get_space` 返回已登记的「构建发布」。省略会话 ID 的首笔 Add 已受理并处理结束，Topic 列表还是空。
- 传 `conversation_id` 时，状态返回 `completed` 和 `open_episode_messages: 2`，原文接口可读两条消息。追加 `到此为止。` 后，原任务的 `open_episode_messages` 变为 0。
- 第 10 个独立会话段处理结束后，任务 `d57e018d-55de-4e06-be1c-052758fca6b4` 返回 Topic `5b6409b4-1e7e-553e-a750-9a5b37b60cf0`。Topic 列表、带 `space_id` 的详情和 Search 都命中同一 Topic，Search 返回 `degraded: []`。
- 将 Search 原样提取出的当前决策交给远程 `chat/complete` 后，回答为「蓝莓构建的验证报告保留 14 天，索引写入的位置为 `artifacts/blueberry/reports.json`」，并注明上述 Topic ID。
- 另从空 Space 执行本文 Bash 脚本，前 9 段的 Topic 数为 0，第 10 段后为 1，脚本以 `PASS 创建 Space、写入、获取 Topic、Search 和回答` 退出。该次 Space 为 `8d8aebad-5a27-4b24-bf50-2f3fe0b55620`，Topic 为 `a60e75cd-1cc0-5b85-9cd8-6d443a5daa0b`。 [查看脚本实测 Topic](http://120.55.166.77:9801/product/get_memory/a60e75cd-1cc0-5b85-9cd8-6d443a5daa0b?space_id=8d8aebad-5a27-4b24-bf50-2f3fe0b55620)
