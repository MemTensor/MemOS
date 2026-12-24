# Installation and removal: init / uninstall

## Installation targets: fixed list of 22

These are the complete product-approved installation targets. Adapter IDs come from this plugin and may differ from an older CLI's `--agent` values. Use the mapping accepted by the actual target version, not a value guessed from its display name.

| # | Supported name | Adapter ID / status |
|---|---|---|
| 1 | Claude Code | `claude-code` |
| 2 | Codex CLI | `codex-cli` |
| 3 | Cursor CLI | `cursor-cli` |
| 4 | GitHub Copilot CLI | `copilot-cli` |
| 5 | Grok Build | `grok-build` |
| 6 | WorkBuddy desktop (macOS, 5.13.1 or later) | `workbuddy` |
| 7 | opencode | `opencode-v1`, distinct from item 20 |
| 8 | pi | `pi` |
| 9 | Prime Agent | `prime-agent` |
| 10 | DeepSeek Harness | `deepseek-harness` |
| 11 | Doubao Work | `doubao-work` |
| 12 | Qianwen Office | `qwenwork-cn` |
| 13 | Kimi Code (2.8.1 or later) | `kimi-code` |
| 14 | ZCode | `zcode` |
| 15 | Qoder | Not in the current registry; adaptation and parameter mapping pending |
| 16 | Trae | `trae` |
| 17 | Factory Droid | `factory-droid` |
| 18 | Devin CLI | `devin-cli` |
| 19 | DeepAgents Dcode | `deepagents-dcode` |
| 20 | opencode 2 | `opencode-v2` |
| 21 | Kilo CLI | `kilo-cli` |
| 22 | Cline CLI | `cline-cli` |

Qoder is an intended target but cannot be installed without implementation. Do not substitute another Agent. OpenClaw, Hermes, Antigravity, CodeBuddy, and Qwen Code are outside this installation list even if older versions or other adapters support them.

WorkBuddy and CodeBuddy differ; Qianwen Office and Qwen Code differ. Handle OpenCode major versions separately. If unspecified, establish the version from reliable information or user selection rather than defaulting to latest. Do not ask again after a version-specific menu selection.

Older CLIs used values such as `claude`, `codex`, `cursor`, `copilot`, `deepseek`, and `cline`. Registered aliases may aid recognition but neither old values nor table IDs can be passed unconditionally to another version. Integration releases must define display-name, alias, CLI-value, and adapter mappings.

## Name recognition and continuation

| Input | Action |
|---|---|
| Standard name or harmless case/spacing difference | Normalize and match without reconfirming the same name |
| Registered unique alias | Use its target; ambiguous abbreviations are not aliases |
| Typo or incomplete name | Propose a reasonable candidate and wait for confirmation |
| Similar candidates or unclear version | Show differences and ask for selection |
| Explicit unsupported installation target | Explain lack of support without substituting |
| Explicit removal target that is not integrated | Report no removal needed without substituting |
| Unrecognized input with no reasonable candidate | Explain and show the relevant candidate set |

Approximate matching supports questions, not execution. Installation candidates come only from the 22 targets; removal candidates come only from reliable current installed-state results.

Example: for “install MemOS for codx,” ask whether Codex CLI was intended, then check the version mapping and execute after confirmation. For removal, first query actual integrations and offer Codex only if present.

Retain original operation, candidate, and canonical ID while waiting. A yes confirms the preceding unique candidate; a number maps to the previously shown ID, not a reordered list. Clarify ambiguous answers and changed targets; stop on cancellation. Recheck current integration and version capabilities across turns or host/configuration changes without asking again about an already resolved name.

## Actual installed integrations

Prefer supported read-only plugin or host status queries. Internally, `listInstalledAgents()` and `GET /api/adapters/installed` return objects whose installation records and adapter checks yield `installed:true`. An internal function is not a shell command; an API path does not supply a discoverable port or authentication contract.

Use the endpoint only with known service location and access rules, or trusted supplied results. Without a reliable entry point, report the limit; do not invent `memos agents list` or scan home directories to infer state.

- Host `--version`, a configuration directory, or an executable does not prove MemOS integration.
- `memos space list` does not describe installation; an unbound Agent may still have removable integration.
- Framework in config is not an installed list.
- Only a successful empty query establishes no integrations. Timeout, parse errors, or unknown sources leave state unknown; stop dependent removal.
- Older installed targets may remain removable even if outside the new installation allowlist. Use actual records and available removal support.

## init

1. Use the specified target, or reliable current host for a request to install MemOS here. Check the list and map to the accepted `--agent` value. Ask only when the unnamed target cannot be established.
2. Resolve name/version ambiguity and verify actual support; list membership alone is not implementation.
3. Check installation where reliably possible. Healthy integration needs no reinstall. For an explicit update/repair request, use supported mechanisms without reinstalling unrelated targets.
4. Collect only genuinely missing configuration and reuse valid settings. Do not demand another API key or invent user/session identities.
5. Execute complete arguments; do not replace Agent questions with a no-argument CLI.

```sh
memos init --agent '<target value accepted by this version>'
```

`--agent` is required. Add other options only when supported and needed. Wait for the same execution, read results, and distinguish configuration writes, registration, and host loading. Report required restart, Hook enablement, or extension trust without claiming complete activation beforehand.

Preserve partial installation results without repeating uncertain writes. Ordinary config reads or failed memory calls do not automatically trigger init.

## uninstall

The target is an Agent's MemOS integration, not the Agent software. Clarify ambiguous pause/disable requests before permanent removal.

| Situation | Action |
|---|---|
| Named, actually integrated target | Execute for its canonical identifier |
| Named, absent target | Report not integrated and stop |
| Nonstandard name | Offer candidates only from actual integrations and wait |
| Explicit current-Agent removal | Resolve trusted host and verify its presence without substituting another |
| No target and empty set | Report nothing to remove |
| No target and one integration | Use that sole target without another name-copying step |
| No target and multiple integrations | Show names and IDs for selection |
| Explicit removal of all integrations | Query the set and execute individually; later “all” covers only the displayed set |
| Query failure or unknown state | Report uncertainty and do not remove |

Requery after cross-turn selection, retaining original numbering and excluding newly added objects. Skip targets already absent. Clarify invalid or ambiguous mixed selections before beginning.

```sh
memos uninstall --agent '<installed target accepted by this version>'
```

Older CLIs support `--yes`/`-y`. Use it only if retained by the current version and intent and target are already clear; it does not replace target validation. Do not start a blocking prompt and guess its answer.

Execute multiple targets individually and retain each result. Stop remaining work on failure or uncertainty to check outcomes. Removal does not require incidental memory search/add.

## Removal scope and reporting

- Remove only the target's MemOS-managed Hooks, extensions, Skills, and rule fragments. Preserve custom rules, other integrations, and files still shared by other adapters.
- Do not delete cloud Spaces, KBs, memory, or bulk-unbind projects. Preserve local history, bindings, and receipts according to the plugin contract.
- Ordinary uninstall does not remove public configuration, PATH, global CLI, or the host.
- Legacy `--remove-config` and `--path` require an explicit matching cleanup request, clear scope, and current support. Global program removal is a separate request.
- Verify absence through supported status queries; distinguish already absent from newly removed, and report failures or remnants.
- Do not blindly retry a timeout or lost receipt. Later absence proves current state, not which uncertain call caused it.

Report targets, actual completed stages, required reloads, and incomplete work. An absent or unsupported name does not justify inventing a repair task.
