# Deletion: delete

Delete only when the user explicitly requests deletion and the target and scope are clear. Outdated, duplicate, or irrelevant search results do not themselves authorize deletion.

```sh
memos delete '<explicitly selected or verified Memory ID>'
```

`memos delete --all` clears personal memory for the current cloud username. Verify the target with `memos config get defaults.user_id` before clearing it. Use it only for an explicit request to clear that personal scope. Cleaning a project does not mean clearing the user account. Do not use legacy `--user-id` to switch users.

## Targets and scope

| Request | Handling |
|---|---|
| Delete a specific Memory ID with clear scope | Validate and execute without repeating the same confirmation |
| Delete the preceding entry, with one clear referent | Use its real ID |
| Delete obsolete rules that may have multiple entries or versions | Search, distinguish candidates, and clarify scope |
| Clear memory | Establish personal, project, or other scope and actual CLI support |

Topic deletion and individual Memory deletion may differ. `show` accepting a Topic ID does not establish `delete` support for it. Do not pass unsupported Topic IDs. Do not select deletions based solely on an empty search, expiration, or ranking. Use [retrieval.md](retrieval.md) and [provenance.md](provenance.md) for identification without broadening scope.

## Execution and results

1. Use complete real IDs; the plugin validates current identity and scope.
2. Track each operation's response. Partial failure is not complete success.
3. Use [status.md](status.md) for returned asynchronous tasks; report direct deletion confirmation as actually returned.
4. Absence from search is not sole proof of deletion. Do not promise deletion of derived copies, messages, or history without an explicit interface guarantee.

After a timeout, check available results without expanding scope or blindly retrying. Report absent objects honestly. Stop on authentication or scope errors without switching identities.

Report confirmed deletions, incomplete items, and actual errors. Do not repeat sensitive content the user asked to forget.
