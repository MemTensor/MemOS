# Saving, corrections, and feedback: add / correct / feedback

## Choose the operation

| Need | Operation and boundary |
|---|---|
| Retain new material, conclusions, explicit preferences, confirmed progress, or reusable experience | `add` |
| An identified record is incorrect or outdated, with evidence for a correction | `correct`: append a correction; do not claim to overwrite the entry |
| Give feedback about content or retrieval | `feedback`: submit feedback text; this does not establish that a specific record changed |
| Preview extraction candidates | `extract`; see [extraction.md](extraction.md) |

A request to update something does not establish that the old record is identified. Irrelevance is not necessarily a factual error.

## Recording judgment and destinations

- Proactively retain useful experience, explicit user preferences, confirmed project progress, important decisions, effective constraints, verified results, and reusable lessons from failures discovered during task work. Use your judgment without waiting for another question or a separate request to remember.
- Save concise records with applicable conditions and necessary evidence. Avoid unverified claims, duplicate material, unrelated uploads, sensitive credentials, and information the user explicitly excludes from retention.
- The plugin handles automatic conversation archiving; do not upload another copy of an entire turn.
- `memos add` optionally accepts `--space-id`. Without it, write to all Spaces bound to the current Agent and project, or personal memory for an ordinary unbound project. A session that lost its last Space through revocation cannot write to personal memory or a replacement Space. Start a new session after access is restored. With it, write only to that bound Space.
- `correct` uses the same destination selection. Its original memory ID is a reference inside a correction message and does not determine the destination Space automatically; check the intended scope.

## Material and confirmed conclusions

Raw material may contain discussions, failed attempts, hypotheses, and disputes. Preserve their nature, order, and actual roles rather than presenting them as confirmed facts. Retain real message IDs, times, and tool-call associations where available; never manufacture them.

A retained conclusion should make sense without this conversation. Include what matters: object, conclusion, scope, preconditions, exceptions, rationale, validation, time, or version. A test establishes only its actual conditions. Attribute a user's preference to that user rather than treating it as a team rule.

If related records exist, distinguish duplicates, additions, and corrections. Skip writes with no new information. Search when useful to assess duplication; a full-store search is not required before every write.

This is a content example, not new API fields:

```text
Conclusion: The release client retries connection timeouts and HTTP 503, but not HTTP 400.
Applies to: The current release API, without generalizing to other APIs.
Evidence: Insert actual code versions, test results, or user confirmation where available.
Unverified: Applicability in other environments remains unknown.
```

## add: text, files, and standard input

```sh
memos add 'Project release notes must include rollback steps.'
memos add 'Release conventions for this project Space.' --space-id '<bound Space ID>'
memos add --input - <<'JSON'
{
  "conclusions": ["Project release notes must include rollback steps."],
  "messages": [
    {"role": "user", "content": "Confirmed: include rollback steps in this project's release notes."}
  ]
}
JSON
```

Choose direct arguments or `--input` with a JSON file or JSON standard input. Both forms support optional `--space-id`. The CLI reads files and stdin locally. `messages` holds material; `conclusions` holds confirmed conclusions. Actual original wording may support them. Replace example quotations with real evidence; never fabricate user confirmation.

With the native tool, pass business arguments such as `{"args":["add","--input","/absolute/path/materials.json"]}`. Complex material can first be saved to a file. Report the route unavailable if reliable hidden execution context is missing.

The program builds cloud `messages[]` and supplies identity and conversation scope. The final `infer=false` and original-evidence contracts are not settled. Do not add that field or claim uploads bypass extraction. The Agent does not supply factual confidence scores.

Native `memos` tools do not have a business stdin stream: never pass `--input -`. Use explicit text or an absolute JSON file path. Relative `--input` paths are rejected to avoid reading the host process directory. The stdin and relative-path Shell examples apply only to the standalone CLI or a host-provided Shell execution with reliable context.

### Attachments

Send only attachments the user asks to retain. Check the target Spaces and use one route per submission. Automatic capture does not initiate attachment uploads.

- CLI accepts optional text followed by `--attach` and one or more paths or cloud-accessible HTTP(S) URLs. You can repeat `--attach`. Relative paths resolve from the shell working directory. Use `--input` separately, without positional text or `--attach`.
- The native `memos` tool uses the same argument array. Use absolute paths for all local files, including those referenced in JSON.
- CLI `--input` and MCP `add_materials` or `add_conclusions` share the message format below. Give each message its own `attachments` array of strings. Set `content` to `""` for an attachment-only message. Use only trusted JSON and verify the paths before submitting. MCP resolves relative paths from the bound project root. All MCP local attachments must stay inside that root. Keep `content` textual. Do not build `image_url` or `file` blocks, repeat the URL in the text, or submit a placeholder as an attachment. For `add_conclusions`, include the required `conclusions` array alongside `messages`.

```sh
memos add 'Keep the approved layout and report' --attach './layout.png' './report.pdf' --space-id '<bound Space ID>'
```

Native `memos` arguments

```json
{"args":["add","Keep the report","--attach","/absolute/path/report.pdf","--space-id","<bound Space ID>"]}
```

Example JSON for `memos add --input ./materials.json` or MCP `add_materials`. Use the CLI flag `--space-id` or the MCP argument `space_id` to select one bound Space.

```json
{
  "messages": [
    {"role": "user", "content": "Initial layout", "attachments": ["./layout.png"]},
    {"role": "user", "content": "Approved revision", "attachments": ["./final.jpg", "https://example.org/report.pdf"]}
  ]
}
```

The plugin identifies JPG, JPEG, PNG, TXT, PDF, DOC, DOCX, JSON, MD and XML by path extension, ignoring URL query parameters. Missing or unsupported extensions produce an error without a network probe. Supply paths or URLs and let the plugin determine types and encode files. Never paste Base64 into commands or chat. Allow at most 20 attachments per request and 10 MiB for the complete local JSON request after encoding.

An accepted receipt confirms submission only. Check each accepted `taskId` with `memos status` or, for a bound project, `get_task_status` using `task_id`. If asked to verify retrieval, search for a detail unique to the attachment.

## correct: append an evidenced correction

1. Identify the old record and intended scope. Use `show`, and source messages if needed, when existing evidence is insufficient.
2. Describe the old claim, currently confirmed facts, and verification. State when and under what conditions things changed, preserving unverified aspects.
3. Submit the correction. JSON accepts nonempty `content` and `reason` strings; put supporting evidence in those fields.

```sh
memos correct --memory-id '<identified Memory ID>' --input - <<'JSON'
{
  "content": "Current rule: the release client retries connection timeouts and HTTP 503, but not HTTP 400.",
  "reason": "The old record included HTTP 400. Replace this example with actual checked code, tests, or user confirmation before submitting."
}
JSON
```

Use a JSON file or stdin, optionally `--space-id '<bound Space ID>'`. The program combines memory ID, correction, and reason into one `role: user` message, uses the existing server Add path and cloud `POST /add/message`, and returns Add receipts. Even success does not establish that the old entry was invalidated, deleted, overwritten, or excluded from future searches. If adoption of new facts needs validation, wait for processing and perform a targeted read.

A request to invalidate an entry without confirmed replacement facts is not a completed correction. Explain the append-only limit. Deletion is a separate operation and is not automatic.

## feedback

```sh
memos feedback 'This query needed production release retry conventions, but results mainly concerned local development; please use this as relevance feedback.'
```

Describe the object, problem, and expected behavior. Keep real memory IDs in text when useful. The current contract defines feedback text, not `--memory-id`, scores, or project Space selection. Do not use feedback as a substitute for cross-scope factual changes whose project semantics are undefined.

## Receipts and reporting

For host `add/correct`, read each Space's result in `data.deliveries`; without bindings, read the personal receipt. Independent CLI personal responses use `data.data.task_id`. Keep real task IDs for accepted destinations. Report failures, unsent targets, and unknown results separately after partial success. Read existing receipts even on nonzero exit. Destination selection applies to this submission; existing automatic-archive settings still govern conversation traces.

Use [status.md](status.md) when the environment supplies the corresponding task-query route.

- Accepted: report submission and real task IDs, not that memory is already effective.
- Completed: report only service-confirmed work. Searchability, old-record invalidation, and topic refresh need their own evidence.
- Network loss or uncertainty: check available receipts or status before retrying, rather than blindly resending.
- Invalid arguments: correct them according to the schema. Stop on identity, scope, or context errors without switching identities or destinations.
