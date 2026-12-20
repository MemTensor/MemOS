# Asynchronous task status: status

Use real asynchronous task IDs returned by add, correct, feedback, or similar operations. This is not a health check; Memory IDs and conversation IDs cannot replace task IDs.

```sh
memos status '<task_id from the submission response>'
```

## Project task receipts

Use the exact `taskId` from an accepted delivery with either `memos status` or MCP `get_task_status` (parameter `task_id`). Both check the current Agent, project, cloud connection, and Space binding against local receipts, including automatic uploads. A missing or out-of-scope receipt cannot establish ownership. Do not change bindings to work around a refusal.

- Personal CLI and project CLI/MCP JSON results use `SUCCESS` for a successful query. Check `data.data.status` for `running` or `completed`. Project receipts also return `data.data.task_id`, `data.data.space_id` and `data.data.accepted`.
- `TASK_FAILED` with `data.data.status=failed` means the service reported a processing failure, even when the CLI exits with code 0.
- A project query error such as `UNAVAILABLE` or `INVALID_RESPONSE` can include `data.data.accepted=true` and `data.data.status=unknown` without a cloud success code. Check the outer status first. Permission or binding failures may return `data=null`. Retain the receipt and avoid duplicate writes.

### Two stages of project memory processing

The first `completed` can mean the cloud accepted the upload. A later `running` means memory extraction is in progress. The next `completed` confirms extraction finished. Polling can miss a stage, so a single `completed` alone does not prove extraction finished. Keep the same task ID and do not resubmit.

## Procedure

1. Keep the actual receipt, operation, and destination scope. Match multiple tasks individually; do not mix automatic-upload tasks with proactive-write tasks.
2. Poll only when later work depends on completion, the user requests waiting, or confirmation is needed. Otherwise accurately report that processing continues.
3. Follow service retry intervals or plugin scheduling. Avoid tight loops. After a reasonable wait, retain the pending state and task ID rather than adding the material again.
4. Report terminal failures and unknown outcomes honestly. An unknown status value is not success.

## Receipt meaning

These are semantic categories, not frozen response enums or field names.

| Evidence | Supported statement | Unsupported inference |
|---|---|---|
| Accepted request with task ID | Submitted, awaiting processing | Already effective or searchable |
| Running task | Processing | Resubmit the same material |
| Explicit processing success | This task completed | Old records invalidated or every derived topic refreshed |
| New content visible in a scoped read or query | Visible under that read or query | Every query will prefer it |
| Explicit failure | This processing failed | Other tasks or the whole store failed |
| Timeout, missing receipt, unknown state | Outcome cannot be confirmed | Write definitely failed and is safe to resend |

If a future interface explicitly combines processing and visibility guarantees, follow that contract; do not infer them.

## Problems and output

- Missing task: check the real ID and current valid scope without guessing IDs or probing other users.
- Status endpoint failure: retain the task ID and report the query failure; do not classify the original write as failed.
- Timeout without a task ID: use supported receipt-checking facilities. If none exist, state the uncertainty and stop automatic resubmission; do not invent idempotency keys or recovery commands.
- Completed task not yet found: query conditions or indexing delay may explain it; do not write again on that basis.

Briefly report operation, actual status, relevant task IDs, and next steps. For example: the correction was accepted and is still processing; whether the old record is no longer used remains unverified. Do not expose credentials or dump the whole internal response by default.
