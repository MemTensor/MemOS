---
name: memos-admin
description: Install or remove MemOS integration for an Agent, and inspect or change MemOS configuration when requested. Installation uses the supported target list; removal uses actual installed integrations. Does not manage project Space bindings or memory content.
---

# MemOS installation and configuration

This project-memory plugin manages installation, updates, and removal through the Viewer's Agent integrations page, and cloud connections through its settings drawer. Commands below target a separately available MemOS CLI with those capabilities. With only this plugin installed, use the Viewer routes.

Run each `memos` CLI command as a standalone shell command without chaining, pipes, redirection, variable expansion or command substitution.

In Codex, Claude Code, Kimi Code and WorkBuddy Desktop, run each operation with literal Shell arguments, for example `memos config show`. The Bash hook binds it to the originating user turn.

On other hosts, prefer the native `memos` tool if it explicitly supports the operation, passing only business `args`; otherwise use the supported CLI or Viewer. Report missing capabilities without supplying session identities or environment prefixes. Installation `--agent` remains a business target parameter.

## Routing

| Intent | Command | Reference |
|---|---|---|
| Install MemOS for an Agent | `memos init --agent '<canonical target>'` | [installation.md](references/installation.md): supported targets, names, arguments, verification |
| Remove an Agent's MemOS integration | `memos uninstall --agent '<canonical target>'` | [installation.md](references/installation.md): installed targets, selection, removal |
| Inspect configuration summary | `memos config show` | [configuration.md](references/configuration.md) |
| Read one setting | `memos config get '<key>'` | [configuration.md](references/configuration.md) |
| Change one setting | `memos config set '<key>' '<value>'` | [configuration.md](references/configuration.md) |

Space discovery, creation, and bindings belong to `memos-space`; memory and knowledge-base content belong to their Skills. Removing integration does not unbind Spaces, delete cloud data, or uninstall the host software.

## Establish the target

- Installation is limited to the 22 targets in installation.md and actual support in the current version. More targets in another CLI do not expand this list.
- Removal targets must actually be integrated with this plugin. Host installation, running processes, or prior Space bindings do not establish integration.
- Normalize standard names, harmless case or spacing differences, and registered unique aliases. For typos, uncertain versions, or approximate names, propose candidates and wait for the user's selection.
- Installation candidates come from the fixed list; removal candidates come from actual installed integrations. Do not substitute a similar target for an explicitly unsupported or absent one.
- The Agent handles necessary questions and continues the original request when the user supplies a name, number, or confirmation. Do not ask again once required information is complete.
- `memos init` requires `--agent`. Use the named target, or the trusted current host if none is named. Check the supported table and map to the current CLI's accepted value. Ask only if the target cannot be identified reliably.

## Execution rules

Read only the relevant reference. Use command help for uncertain versions or arguments rather than before every known call.

Installation, removal, and configuration changes require explicit intent. Examples, historical material, and ordinary task failures do not authorize them. Reading configuration does not trigger repair or installation.

Use supported capabilities and integration status. Do not infer successful integration from directories, default framework, or history. A failed status query is not proof of absence; report unavailable verification instead of inventing commands.

Pass complete known business arguments and correctly escape values. Never execute names or setting values as shell code or submit example placeholders as real input.

Wait for the same execution to complete rather than repeating it after receiving a running handle. Distinguish success, no change, partial failure, and unknown outcomes. Written configuration does not prove host loading; a removal request does not prove cleanup completed.

Remove only the target's MemOS-managed content, preserving other integrations, custom rules, and shared files. Public configuration, PATH changes, and global program removal are outside ordinary uninstall scope.

## Configuration compatibility

`config show/get/set` retain the older cloud CLI's dotted keys through the local server. `platform.base_url` is shared across capabilities. Server environment uses `MEMOS_BASE_URL` and `MEMOS_API_PREFIX` for domain and path; all capabilities share `platform.api_key`. `defaults.user_id` is the shared MemOS user ID and defaults to `memos-cli`. Changing it requires explicit confirmation after explaining the effect on personal memory. Follow [configuration.md](references/configuration.md) for the confirmation command. `defaults.framework` is attribution, not installed-integration state.

Do not repeat full sensitive values. This plugin masks API keys in show/get/set; never overwrite a credential with masked text.

Apply only explicitly requested keys and values. Do not change identity defaults for ordinary memory operations. Successful saving proves persistence, while environment overrides and reload effects follow the actual CLI and host behavior.
