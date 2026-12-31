---
title: Scheduler Status
desc: Monitor the lifecycle of MemOS asynchronous tasks, including task progress, queue backlog, and system load.
---

**API Paths**:
* **System overview**: `GET /product/scheduler/allstatus`
* **Task status query**: `GET /product/scheduler/status`
* **User queue metrics**: `GET /product/scheduler/task_queue_status`

**Description**: These endpoints provide observability for the asynchronous memory-production pipeline. You can track a specific task, monitor Redis queue backlog, and inspect global scheduler metrics.

## 1. Core Mechanism: MemScheduler

In the open-source architecture, **MemScheduler** handles time-consuming background work such as LLM memory extraction and vector index construction:

* **Status transitions**: A task moves through states such as `waiting`, `in_progress`, `completed`, or `failed`.
* **Queue monitoring**: Task distribution is based on Redis Stream. Monitoring `pending` and `remaining` counts helps estimate processing pressure.
* **Multilevel observability**: Inspect status from three perspectives: a single task, a single user's queue, or a system-wide summary.

## 2. Endpoint Details

### 2.1 Task Status Query (`/status`)

Use this endpoint to track the current execution stage of a specific asynchronous task.

| Parameter | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| `user_id` | `str` | No | Unique identifier of the user, used for personal-memory tasks. Without it only the project-memory task is read. |
| `task_id` | `str` | No | If provided, only this task is queried. Required without `user_id`. |
> With `task_id` the project-memory task is read first (looked up by `task_id`; its project is checked by the gateway):
> * Found, with `user_id`: the personal-memory status of the same task is merged in. The task is `in_progress` while either part is `waiting` / `in_progress`, otherwise `failed` if either part is `failed` / `cancelled`, otherwise `completed`; the result carries `memory_views.project`. Without a personal part only the project part is returned.
> * Found, without `user_id`: only the project part.
> * Not found: with `user_id` personal memory is queried as before; without it, 404.
>
> The project part carries no usage metrics. Neither `user_id` nor `task_id`: 422.

**Status values**:
* `waiting`: The task has entered the queue and is waiting for an available worker.
* `in_progress`: A worker is extracting memory with an LLM or writing to storage.
* `completed`: Memory has been persisted and vector indexes have been synchronized.
* `failed`: The task failed.

#### Project memory evaluation

Use `GET /product/scheduler/eval_status?task_id=...` to poll only the project memory part of an Add task. Enable the project memory plugin and set `PROJECT_MEMORY_ENABLE_EVAL_STATUS=true` before starting the evaluation server. This route is disabled by default. The gateway must restrict access to evaluators and verify project ownership. A missing or blank task ID returns 422. An unknown project task returns 404.

The existing `/status` maps both open and finished project Episodes to `completed`. For evaluation, read `data[0].status` from `/eval_status`. The first matching row applies across all Episodes and Spaces of the task.

| Condition | Status | Action |
| --- | --- | --- |
| Any Episode at stage 1–4 | `running` | Keep polling |
| Any remaining Episode at stage 0 | `episode_open` | Wait for closure and keep polling |
| All Episodes finished with at least one at stage 6 | `failed` | Stop and record failure |
| All Episodes at stage 5 | `completed` | Stop. Project Add processing succeeded |

Each item in `data[0].episodes` includes the Episode ID and internal stage, for example `{"episode_id":"ep1","stage":0,"stage_name":"EPISODE_OPEN"}`. Set a polling timeout. The query leaves open Episodes untouched. A completed task may produce no new Topics or still have background Formation pending.

### 2.2 User Queue Metrics (`/task_queue_status`)

Use this endpoint to monitor the Redis task backlog for a specific user.

| Parameter | Type | Required | Description |
| :--- | :--- | :--- | :--- |
| **`user_id`** | `str` | Yes | User ID whose queue status should be queried. |

**Core metrics**:
* `pending_tasks_count`: Number of tasks delivered to workers but not yet acknowledged.
* `remaining_tasks_count`: Number of tasks still queued and waiting for assignment.
* `stream_keys`: Redis Stream keys matched by the query.

### 2.3 System Overview (`/allstatus`)

Use this endpoint to retrieve global scheduler health, typically for an admin dashboard.

* **Core response fields**:
  * `scheduler_summary`: Current scheduler load and health.
  * `all_tasks_summary`: Aggregated statistics for running and queued tasks.

## 3. How It Works (SchedulerHandler)

When you send a status request, **SchedulerHandler** performs the following operations:

1. **Cache lookup**: Reads the latest progress for `task_id` from Redis status cache.
2. **Queue inspection**: For queue metrics, calls Redis commands such as `XLEN` and `XPENDING` to analyze Stream state.
3. **Metric aggregation**: For global status, aggregates metrics from all active nodes into a system-level summary.

## 4. Quick Start

These endpoints are served directly by the open-source Server (`server_api`, router prefix `/product`) and can be called with plain HTTP requests. The example below polls task status until completion:

```python
import time

import requests

# Address of your self-hosted MemOS Server (add an Authorization header if auth is enabled)
base_url = "http://localhost:8000"

# 1. System overview: inspect overall MemOS health.
resp = requests.get(f"{base_url}/product/scheduler/allstatus", timeout=10)
resp.raise_for_status()
global_res = resp.json()
print(f"System summary: {global_res['data']['scheduler_summary']}")

# 2. Queue metrics: inspect backlog for a specific user.
resp = requests.get(
    f"{base_url}/product/scheduler/task_queue_status",
    params={"user_id": "dev_user_01"},
    timeout=10,
)
resp.raise_for_status()
queue_res = resp.json()
print(f"Remaining tasks: {queue_res['data']['remaining_tasks_count']}")
print(f"Pending tasks: {queue_res['data']['pending_tasks_count']}")

# 3. Task progress: poll a specific task until it finishes.
task_id = "task_888999"
active_states = {"waiting", "pending", "in_progress"}
while True:
    resp = requests.get(
        f"{base_url}/product/scheduler/status",
        params={"user_id": "dev_user_01", "task_id": task_id},
        timeout=10,
    )
    resp.raise_for_status()
    items = resp.json().get("data", [])  # data is a status list: [{"task_id": ..., "status": ...}]
    statuses = {item["status"] for item in items}
    print(f"Task {task_id} status: {statuses or 'empty'}")

    if not statuses or statuses.isdisjoint(active_states):
        break
    time.sleep(2)
```
