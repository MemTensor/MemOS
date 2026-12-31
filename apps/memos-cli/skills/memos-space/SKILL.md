---
name: memos-space
description: Manage MemOS Space associations for the current Agent and project. List account Spaces or local project bindings, create and bind a Space, bind an existing Space, or unbind it. Use for storage-location questions and explicit association changes; not memory retrieval, cloud Space deletion, or organization membership.
---

# MemOS project Spaces

## Space operations in this plugin

When an integrated Agent starts or resumes a session, the plugin checks bindings using the trusted project directory. If unbound, it automatically creates and binds a Space named after the project folder; existing bindings remain. This does not depend on reading a Skill or executing a command. Success uses existing history-backfill rules, and the ordinary business turn that triggered initialization still uploads normally. While creation is in progress, wait for its result. If automatic creation fails or the response is lost, the project remains unbound. The next new session retries automatically. A user can also request creation or bind an existing Space immediately. A lost response may mean the Space already exists. After the last Space is unbound, later conversation triggers initialization again. Paused uploads do not automatically initialize.

Use `memos space` to inspect account Spaces or explicitly inspect/change project associations. `scope=account` queries cloud Spaces for the current key. `scope=project` reads local bindings for the current directory, combining Agents and deduplicating Space IDs. The host associates the project and the server resolves it; do not pass paths, Agent IDs, or context.

Run each `memos` CLI command as a standalone shell command without chaining, pipes, redirection, variable expansion or command substitution.

In Codex, Claude Code, Kimi Code and WorkBuddy Desktop, run each operation with literal Shell arguments, for example `memos space list --scope project`. The Bash hook binds it to the originating user turn.

On other hosts, prefer the host's native `memos` tool, passing only business `args`, for example `{"args":["space","create"]}`. Command examples map to equivalent arrays. Use Shell CLI only with reliable hidden current-turn context automatically supplied by the host. Otherwise report the route unavailable without filling identities, adding environment prefixes, or guessing sessions from files.

| Intent | Operation |
|---|---|
| Inspect bindings or memory location | `memos space list --scope project`; show returned project root, names, and full Space IDs |
| Bind an existing Space | `memos space bind --space-id '<Space ID>'`; if missing, discover with account scope and ask for selection; preserve other bindings |
| Create and bind | Run `memos space create` directly; name and domain are optional, so do not ask for them when omitted |
| Unbind | `memos space unbind --space-id '<Space ID>'`; a full ID allows offline removal; otherwise select only from project-scope bindings; names must match exactly and uniquely |
| List account Spaces | `memos space list --scope account`; the server calls `/list/space` using the configured key; account is also the default |

```sh
memos space create
```

`--name` and `--domain` are independently optional. Use a supplied name; otherwise the server uses the trusted project root's folder name and retains its path locally for the Viewer. Domain has no default; when explicit, its trimmed length must be 1–24 Unicode code points. The cloud creation body includes only `space_name`, not domain or local path. Do not claim optional domain was registered in the cloud.

Read the returned overview after creation where available. Binding an existing Space requires verified access for the current cloud connection. A complete account refresh removes local bindings to Spaces that are no longer accessible on this connection. Wait for the same call's final receipt. Report full `data.spaceId` on creation; if binding fails with `error.spaceId`, retain that already-created ID. After a timeout, report the risk of a duplicate. Do not repeat the same command automatically in this turn.

After `memos space bind` returns `BOUND`, report success and run `memos space list --scope project`. Show the project and a numbered list of all bound Spaces with names and full IDs. Mark the entry matching the bind receipt's `data.spaceId` as “Newly bound” in the user's language. Only if the verified list contains at least two distinct IDs, ask once whether to unbind one or more older Spaces or skip. Keep all bindings unless the user explicitly selects older Spaces. See [binding.md](references/binding.md#after-a-new-binding).

For unbinding, use explicit full IDs or verified local bindings. Without a target, query project scope: stop if empty, use a sole binding directly, or ask among multiple results. Execute multiple targets individually. Preserve original number-to-ID mappings across turns and recheck project root and targets with the current route. Unbinding removes that directory's association to the Space across Agents, preserving other directories, cloud Spaces, and memory. Report actual identity or service errors.

See [discovery.md](references/discovery.md) for scope and [binding.md](references/binding.md) for selection, continuation, and receipts. Memory content belongs to `memos-memory`; installation and configuration belong to `memos-admin`.
