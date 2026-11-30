---
name: memos-unbind-project-space
description: Unbind one or more MemOS Spaces from the current project on an explicit removal request, with or without Space IDs. Query current bindings when no target is specified, unbind a sole space directly, or let the user select multiple spaces; remove only the current Agent–project pair's local bindings.
---

# Unbind a Project Space

Understand natural requests to unbind, remove a link, or stop connecting to a space, project, or organization in the user's language. The user must clearly intend to remove a binding. Ordinary discussion, code examples, an ID on its own, or a question about existing bindings is not an unbinding request. Interpret organization as a Space only in the context of MemOS space associations, not actual enterprise organization management. Ask questions and report results in the user's language.

## Determine the Targets

When the user explicitly supplies one or more Space IDs, use those targets without additional confirmation. When the user clearly requests unbinding but does not specify a target, query the current bindings first:

```sh
memos-pm spaces
```

This query takes no arguments. Prefer the host's current-turn space-listing launcher when supplied. Use only the returned current Agent and project bindings, not cloud listings or historical records.

- EMPTY: Report that this Agent and project have no bound spaces and finish without an unbinding call.
- FOUND with one space: Unbind that returned Space ID directly, without asking the user to copy its ID or confirm again.
- FOUND with multiple spaces: Show a numbered list of cached names and complete Space IDs, identifying the Agent and project. For an empty name, say that the name is not cached. Ask the user to select one or more entries using numbers such as `1,3`, explicit IDs, or `all`. Use a native multi-select control if available; otherwise use a text list. Wait for the selection before unbinding.
- CONTEXT_MISSING / UNAVAILABLE: Report the actual error and stop. Do not treat a failed query as an empty list.
- INVALID_INPUT: Correct the query by using the zero-argument command; do not ask for identity parameters. If it still fails, report the error and stop without unbinding.

If the user explicitly requests all current bindings, query first and use the returned IDs without an extra selection round. If the user specifies a name, query the current bindings to resolve it; use an exact, unambiguous cached-name match, and ask for a selection when the name is missing or ambiguous. Never substitute the sole bound space for a different requested target.

## Continue a Selection

The original unbinding request remains valid while the user supplies the selection, unless the user cancels or changes the request. Map numbers to the IDs in the previously displayed list, not the order of a new query. An `all` response selects only the displayed IDs. Do not add spaces bound after that list was shown.

On the selection turn, use the new current-turn launcher to query again. Compare the returned `agentType` and `root` with the original list. If the scope changed or the original list cannot be recovered reliably, show the current list and ask for a new selection. Never reuse a previous turn's launcher or guess the previous mapping.

Deduplicate the selected IDs and resolve every invalid or ambiguous selection before making any unbinding calls. For IDs selected from the displayed list that are no longer bound, report that they are already absent and skip them; do not claim this request removed them. Explicit IDs outside the displayed list must be clearly supplied as new targets, not inferred from names or invalid numbers.

## Execute the Selection

```sh
memos-pm unbind --space-id '<Space ID determined above>'
```

Provide only the Space ID. The host supplies the current Agent, project directory, and user-turn identity automatically. Do not pass context, directory, Agent, or session parameters, and do not set identity environment variables yourself. If the host supplies a current-turn unbinding launcher, prefer that exact launcher and replace only the Space ID. Do not reuse a launcher from another session or an earlier turn. Do not guess the project from a tool's temporary working directory or the most recent session.

Call the existing command once per selected ID, sequentially, using a separate tool invocation for each command. Do not combine calls into shell loops, chained commands, or mixed JavaScript scripts. Each call is independent; multiple unbindings are not an atomic transaction. Do not add another confirmation after the targets are clear.

Continue after UNBOUND or NOT_BOUND. On INVALID_INPUT, CONTEXT_MISSING, or UNAVAILABLE, stop the remaining calls and retain the results already received. If a response is lost, query the bindings when a valid current identity is available, but do not automatically retry. A later absence proves only the current binding state, not that the uncertain call removed it.

Quote each ID correctly in the shell so that special characters are not executed as commands. Do not read configuration or API Keys, call cloud endpoints directly, delete a cloud Space, or delete memories.

## Report the Result

- UNBOUND: Report the actual returned Agent, project, unbound Space ID, and cached name, together with the remaining bindings. If the name is empty, describe it as not cached in the user's language.
- NOT_BOUND: Explain that the current Agent–project pair was already not bound to this ID and no change was needed. Do not claim that an association was just removed.
- INVALID_INPUT: Ask the user to correct the Space ID, not to provide routing parameters.
- CONTEXT_MISSING: The current host identity is missing or expired. Do not fall back to old identifiers; explain that the integration must be updated or a new user turn started.
- UNAVAILABLE: Report the actual error. A network interruption may leave the result unconfirmed; check the current bindings first. Do not retry automatically or claim success.

For multiple targets, summarize which IDs were unbound, already absent, failed or unconfirmed, and not attempted. Report names and the remaining bindings from the latest successful response or verification query, identifying the Agent and project. If current remaining bindings could not be verified after an error, say so rather than presenting an older list as current. Never report the entire selection as successful when only part completed.

Remove only the local association between the current Agent–project pair and the specified Space. Preserve other spaces and bindings of the same Space belonging to other Agents or projects. Preserve the cloud Space, existing traces, and upload receipts. Cancel this destination's unfinished queued deliveries. An already issued network request cannot be recalled; its actual result is still recorded.

If spaces remain, collection and memory operations continue with those spaces. Removing the final space stops collection, memory injection, retrieval, and upload for this Agent–project pair. Rebinding does not automatically restore cancelled queues. The unbinding tool call and its corresponding result are excluded from memory traces; other task content in the same turn is retained.

See the [CLI contract](references/cli-contract.md) for the response structure and exit codes.
