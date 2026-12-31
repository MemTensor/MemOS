# Configuration: config show / get / set

The local server retains dotted keys from the older cloud CLI. Personal and project operations share one URL, API key and current cloud username. The plugin supports `--format json|text`. Older behavior below is migration context; the current plugin contract takes precedence.

| Need | Command | Required input |
|---|---|---|
| Configuration summary | `memos config show` | None |
| One setting | `memos config get '<key>'` | Key path |
| Change one setting | `memos config set '<key>' '<value>'` | Key path and value |

Ask only for missing required values. Map natural-language names only to clearly identified existing keys. A read does not authorize changes or reinitialization.

## show

```sh
memos config show
```

The older cloud CLI displays a masked or unset API key, Base URL, Source, and Framework, plus default User ID, Conversation ID, Agent ID, App ID, Run ID, and Multi-view where applicable.

Configuration is not an installation or binding inventory. Do not infer integration from framework. Current plugin JSON retains the unified `ok/status/data/error` envelope.

## get

```sh
memos config get platform.base_url
memos config get defaults.user_id
```

`platform.api_key` reads return masked presence information, never the full key. show/get/set do not echo complete credentials.

| Key | Meaning / type |
|---|---|
| `platform.api_key` | Cloud API key, string |
| `platform.base_url` | Shared cloud URL, string |
| `defaults.user_id` | Current cloud username shared with Viewer. Use 1–20 ASCII letters, digits, underscores or hyphens. |
| `defaults.conversation_id` | Default conversation ID, possibly empty string |
| `defaults.framework` | Default framework attribution, possibly empty string |
| `defaults.agent_id` | Default Agent ID, possibly empty string |
| `defaults.app_id` | Default app ID, possibly empty string |
| `defaults.run_id` | Default run ID, possibly empty string |
| `defaults.multi_view_enabled` | Multi-view boolean |

Preserve key names and existing constraints. Identity defaults are legacy configuration; change them only when explicitly requested, not to bypass routing or permission failures. The installation allowlist does not define a new framework enumeration.

## set

```sh
memos config set defaults.user_id '<requested username>'
memos config set platform.base_url '<requested service URL>'
memos config set defaults.multi_view_enabled true
```

A rename applies to new requests immediately and preserves Space bindings. Reads only use the current username. Automatic retries of already submitted batches retain the original username. Key and value are positional arguments handled by the CLI model. Do not invent unset/reset, bulk JSON, empty-value syntax, or new keys. Correct actual type errors without assuming every setting accepts arbitrary text.

On first upgrade, `~/.memos/config.yaml` contributes only credentials and identity defaults. Thereafter the server stores plugin configuration in its data directory's `config.json`. Do not bypass the CLI to rewrite files. Sensitive values remain masked.

## Environment and reloads

New installations have no default cloud URL. Use a complete service URL for `platform.base_url`. Only Viewer appends `/api/openmem/v1` when given an origin alone. The running server reloads edits to `baseUrl` and `apiKey` in its data directory's `config.json` without restarting. Clearing the effective URL stops new cloud requests.

Server environment overrides files. `MEMOS_BASE_URL` has no default. `MEMOS_API_PREFIX` defaults to `/openmem/v1` and cannot supply a missing domain. Their combined URL serves all capabilities, using `MEMOS_API_KEY`. Supported defaults also include `MEMOS_CONVERSATION_ID`, `MEMOS_FRAMEWORK`, `MEMOS_AGENT_ID`, `MEMOS_APP_ID`, `MEMOS_RUN_ID`, and `MEMOS_MULTI_VIEW_ENABLED`. `MEMOS_USER_ID` does not override the configured cloud username. Overrides are not persisted; a running server needs a restart to read new environment values.

A saved value may therefore differ from a subsequent effective get/show value. Explain this possibility and inspect within the requested troubleshooting scope; do not repeatedly set it or remove environment settings unasked. Framework may also come from runtime detection.

## Results and errors

Answer the requested read or report the saved setting without claiming verified cloud connectivity, retrieval, or all-host operation. Read back non-sensitive values when verification is requested, accounting for environment overrides.

Use actual exit status and output for invalid keys, type errors, and write failures. Partial output does not prove success. Ask for required missing arguments rather than starting incomplete commands. Configuration failures do not automatically trigger init/uninstall or changes to other integrations.
