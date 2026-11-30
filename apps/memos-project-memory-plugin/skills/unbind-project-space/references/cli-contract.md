# Project Unbinding CLI Contract

```sh
memos-pm unbind --space-id '<Space ID determined by the Skill>'
```

Accept exactly one nonblank Space ID. The user may supply the ID explicitly, or the Skill may determine it from the current local bindings according to its sole-space or selection rules. A missing ID remains invalid at the CLI level; the Skill first uses the existing zero-argument `memos-pm spaces` command under the existing listing contract.

Do not accept context, directory, Agent, session, or turn parameters. The host's native environment, execution-time bridge, or current-turn launcher supplies the current identity automatically. A dedicated launcher uses `'<node>' '<existing current-turn launcher>' unbind --space-id '<selected Space ID>'`. Reject missing, conflicting, or expired identity; do not guess the project from the most recent session or a tool's working directory. A selection made in a later turn uses that turn's identity and a fresh query to check the original Agent, project and selected IDs; displayed numbers retain their original ID mapping.

For multiple targets, the Skill makes sequential, separate single-ID calls using the existing endpoint. There is no batch argument, new status, or transaction spanning the calls. Continue after UNBOUND or NOT_BOUND; stop on other statuses and report completed, already absent, failed or unconfirmed, and unattempted targets separately. Do not automatically include newly bound spaces in an earlier selection or retry an uncertain call.

stdout contains one JSON object. UNBOUND and NOT_BOUND have `ok:true` and exit 0; all other states have `ok:false` and exit 1.

- UNBOUND / NOT_BOUND: `{ok:true,status,data:{agentType,root,spaceId,name,spaces:[{spaceId,name}]},error:null}`. name is the destination's cached name, or an empty string if unavailable. spaces contains the bindings remaining after the operation.
- INVALID_INPUT / CONTEXT_MISSING / UNAVAILABLE: `{ok:false,status,data:null,error:{message}}`.

UNBOUND means the specified association was removed from the current Agent–project pair. NOT_BOUND means that ID was never bound to this pair or has already been unbound. Repeated operations do not create a project or an empty association. Missing or expired identity and lookup errors must not be reported as NOT_BOUND.

Operate only on local SQLite. Do not require a cloud Key or call cloud deletion, creation, or lookup endpoints. Reuse the existing unbinding transaction: cancel this destination's unfinished queued deliveries and close the collection window when the final binding is removed. Preserve existing traces, snapshots, receipts, and the cloud Space. An already issued request cannot be recalled, and its actual response is still recorded. Other projects, Agents, and Spaces remain unchanged. Rebinding does not automatically restore cancelled queues.

Exclude explicit standalone unbinding tool calls and results associated by a reliable call ID from task traces. Preserve mixed scripts when they cannot be separated reliably; do not delete other task content in the same turn. Do not retry automatically after a network response is lost. Check the actual binding state first.
