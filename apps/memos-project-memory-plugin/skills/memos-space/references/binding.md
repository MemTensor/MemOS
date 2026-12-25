# Creation, binding, and unbinding: space create / bind / unbind

See the [Space Skill](../SKILL.md) for current commands. Name and domain are optional; creation without business arguments is complete and can execute directly.

## Interaction

The Agent handles necessary questions; the CLI validates and executes. Apart from the optional unbind prompt after a new binding, ask only for required targets or real ambiguity. Missing optional name/domain must not trigger a question.

Retain intent, original Agent/project scope, confirmed business arguments, and displayed target mappings in the conversation. Do not create extra persistent files or databases to track the interaction.

1. Distinguish creation, binding, and unbinding. Explaining a feature does not mutate anything.
2. Inspect supplied values and ask only for required gaps or ambiguity, through a supported form or normal language.
3. Wait for required answers without submitting incomplete commands or placeholders. Create without name/domain is complete.
4. Continue the original request when a reply supplies fields, IDs, or numbers; it need not repeat the operation verb.
5. Clarify only ambiguity and preserve other valid values. Apply the latest explicit corrections.
6. Stop on cancellation. For a changed operation, retain only applicable explicit information.
7. Execute when required arguments and scope are clear, without another confirmation. If host/project changed or cannot be verified, clarify the intended project before applying an old request.

Keep business arguments across turns; the plugin supplies fresh execution context on each invocation. If the route is unavailable, stop changes without asking users for internal identifiers.

## Create and bind

For explicit creation in a valid scope, invoke through the supported host route directly. Omit absent optional arguments rather than supplying empty strings, placeholders, or guesses from directory/language/task content.

| Supplied values | Command |
|---|---|
| Neither | `memos space create` |
| Name only | `memos space create --name 'Release tools'` |
| Domain only | `memos space create --domain 'Programming'` |
| Both | `memos space create --name 'Release tools' --domain 'Programming'` |

Pass explicit values faithfully and escape them. Clarify genuine name/domain ambiguity without demanding the other option. If the CLI rejects a value, address that value alone; omitted options remain optional.

All four forms are complete commands, not CLI interview starters. The host supplies current-turn identity; the server resolves the root. A supplied name wins; otherwise the server uses the root's folder name. The path stays local for the Viewer. Temporary tool cwd changes do not retarget creation.

Domain has no default and does not enter the cloud creation request. That body includes only `space_name`, excluding local path, domain, and project identity. Report the actual name, full ID, and binding result rather than claiming cloud domain registration.

Creation adds a binding for the current Agent and project while preserving existing bindings. Equal names do not prove equal Spaces or justify substituting bind for create. Let the program enforce binding limits without unbinding other targets.

### Results

| Result | Report and boundary |
|---|---|
| `ok:true`, `CREATED`, nonempty `data.spaceId` | Created and bound; show actual name, full ID, project |
| `BINDING_FAILED`, valid `error.spaceId` | Created but not bound; retain ID, do not create again |
| `BINDING_FAILED`, no reliable ID | Binding failed and creation is not confirmed; invent no ID |
| `CREATE_UNCERTAIN`, timeout, disconnection | Report the risk of duplicates. The user can retry creation or bind an existing Space. If still unbound, the next new session can auto-create. |
| Explicit input, context, or prerequisite failure | Report incomplete work; correct only actual missing values |
| Invalid, contradictory output or success without ID | Outcome unconfirmed; do not report success |

Wait for the same running call. After partial success, report without automatic recovery binding or recreation. If the user later asks to bind the newly created Space, reuse the trusted receipt ID after checking the original project; no retyping is needed. The receipt alone does not instruct automatic recovery.

## Bind existing Space

Use the full user-provided ID or clearly referenced trusted creation receipt. Otherwise query `memos space list --scope account`, show names/full IDs, and ask. Account inventory is not project binding state. The server validates current turn, Agent, and project before writing SQLite. Binding by ID requires access confirmed for this cloud connection within the past five minutes. If access cannot be verified, report the failure. A cached name alone cannot authorize a binding.

```sh
memos space bind --space-id '<full Space ID>'
```

- `BOUND`: show actual name, ID, Agent, project, and added association, then follow [After a new binding](#after-a-new-binding).
- `ALREADY_BOUND`: no change needed; skip the unbind prompt. Do not repeat or reset upload boundaries.
- `INVALID_INPUT`: correct only the target parameter.
- `CONTEXT_MISSING`: stop without restoring historical identity.
- `UNAVAILABLE` or lost response: report uncertainty; query project bindings before deciding next steps. Do not automatically retry bind.

A later bound state proves current association, not that a particular lost-response call created it.

### After a new binding

1. Run `memos space list --scope project` and verify the project against the bind receipt. If the query fails, the project changes, or the new ID is missing, report the discrepancy without retrying the bind or offering to unbind.
2. Number all distinct Space IDs, show each name and full ID, and mark the receipt's `data.spaceId` as newly bound. If it is the only Space, stop here.
3. With two or more Spaces, ask once in the user’s language. For example, “Which older Spaces would you like to unbind? Reply with one or more numbers or IDs, or say ‘skip’ to keep all bindings.”
4. Wait for explicit selections. In this prompt, “all” covers only the displayed older Spaces. Never include the new ID. On skip, make no changes. For selected targets, follow [Cross-turn selection](#cross-turn-selection) and unbind one ID at a time.

## Unbind

Explicit unbind intent is required. A full ID can be used directly for local removal. Otherwise query `memos space list --scope project` and choose only that directory's bindings, aggregated across Agents and deduplicated by ID. See [discovery.md](discovery.md).

| Request / verified state | Action |
|---|---|
| Explicit full IDs | Use them without another selection round |
| No target, no bindings | Report no change needed |
| No target, one binding | Use its ID directly |
| No target, several bindings | Show numbers, names, full IDs; ask for selections |
| Explicitly unbind all current Spaces | Verify the target set and execute without reconfirming all |
| Exact unique name match | Use its ID |
| Duplicate, absent, or ambiguous name | Clarify; do not substitute another sole binding |
| Query failure or unknown identity | Stop without assuming an empty set or guessing |

A selection can accept numbers, names, full IDs, or all. Preserve clear names and IDs even with a multiselect UI.

### Cross-turn selection

1. Map numbers to previously displayed IDs and require unique names. Clarify invalid or ambiguous mixed choices before executing any subset.
2. A reply of all selects only those displayed IDs, excluding later additions.
3. Requery project scope to verify the original root and selected targets. If scope or mapping changed, clarify rather than inferring from account results.
4. Reordering does not change original numbering. Skip targets already absent, reporting their current state without claiming a new removal.
5. Deduplicate IDs. A newly explicit full ID is a new target; invalid numbers or approximate names cannot imply one.

Example: after `1 -> ID-A`, `2 -> ID-B`, a reply of 1 still selects ID-A if the new order is ID-B, ID-A, ID-C.

```sh
memos space unbind --space-id '<explicit full Space ID>'
```

Use one ID per call, sequentially for multiple targets. No-argument calls or invented batch flags are unsupported; the batch is not one atomic transaction.

- `UNBOUND`: record the newly removed target and returned remaining bindings.
- `NOT_BOUND`: already absent; do not count it as newly removed.
- Continue after either result. Stop remaining operations on input, context, or service errors, retaining prior results.
- Do not blindly resend a lost-response call. Check trusted current bindings; later absence alone does not prove that unknown call succeeded.

Report removed, already absent, failed/unknown, and unattempted targets separately. Use latest confirmed remaining bindings, not stale pre-error state.

## Side effects and activation

Unbinding atomically removes this directory's association to the Space across all Agents. It preserves other directories, cloud Space, memory, history, and receipts. The plugin handles pending deliveries according to its contract; already sent network requests cannot be recalled, so do not promise cancellation of every in-flight upload.

Rebinding does not automatically restore canceled queues. Successful binding does not prove all history was backfilled; removing the last binding does not establish that personal memory stopped. Capture windows, backfill, and nonproject behavior follow implementation and receipts. Do not manually backfill or clean queues.

Creation/binding overviews can provide background; an empty overview does not invalidate success. Report only confirmed names, IDs, projects, states, and limits without exposing keys or presenting internal identity as a Space ID.
