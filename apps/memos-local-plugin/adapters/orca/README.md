# Orca native Chat and terminal preview

Claude Code, Codex and OpenCode share local memory across native Chat tabs and
terminal panes in one local Orca worktree on macOS. Claude Code and Codex search at `UserPromptSubmit`, return relevant
context in `hookSpecificOutput.additionalContext`, and capture the original
prompt plus the final assistant text at `Stop`. A recall miss still allows
capture. OpenCode uses its plugin API to perform the same operations.
No changes to the Orca application are required.

## Install on macOS

Use Node 22+ and the package's normal build from `apps/memos-local-plugin`.
The service uses the cached `Xenova/all-MiniLM-L6-v2` model under
`~/.cache/memos/models` in offline mode. Verify the model is present first.
A missing cache can leave stored turns without vectors and recall can be empty.
MemOS uses no remote LLM in this preview. Lightweight retrieval may log
`llm_filter.failed` for the disabled model and retain the ranked candidates.

Run these commands from `apps/memos-local-plugin` with the package dependencies
installed. Keep this checkout, its dependencies and its Node binary available.
The command builds the adapter and registers its absolute path.

```sh
npm run orca:install
npm run orca:status
```

Review the two new MemOS Orca commands for `UserPromptSubmit` and `Stop`
in Codex `/hooks`. Approve only the intended commands. Open fresh Orca
sessions. The installer does not change trust decisions, log into a
provider or override disabled hooks. Status checks the two JSON files,
the OpenCode plugin entry, the MiniLM cache and responsive services. A configured hook may still be
waiting for client approval.

- The installer appends both events in `~/.claude/settings.json` and
  `~/.codex/hooks.json`. It respects `CLAUDE_CONFIG_DIR` and `CODEX_HOME`.
  Use the same environment for install, status and uninstall. If you
  previously used manual Orca hooks, remove those entries first, including
  any project-scoped duplicates.
- OpenCode loads `~/.config/opencode/plugins/memos-local-orca.js` (under
  `$XDG_CONFIG_HOME` if set). The installer leaves existing third-party
  plugins intact and refuses to overwrite an edited entry. Use the same
  config directory in Orca and during installation. No provider settings
  are installed. Open a **new** Chat after installing or upgrading.
- Set `MEMOS_ORCA_HOME` before installation to choose an absolute private
  data directory. The commands include the selected path so native Chat
  does not depend on shell exports. Reinstalling repairs missing entries.
  The private `install.json` includes the original settings. Protect it
  like the client configuration files.
- The first Orca request starts a local worker on demand. A per-workspace
  SQLite lock prevents competing workers from serving the same database.
  Idle workers exit after 65 minutes. An open Viewer polling the worker keeps it active. An empty services list is normal
  before first use. No login item or system daemon is required.

## Open the workspace Viewer

Run this in an Orca terminal at the local worktree root.

```sh
~/.memos-orca/viewer
```

For a custom memory home use `"$MEMOS_ORCA_HOME/viewer"`. From the plugin
checkout you can instead run `npm run orca:viewer -- --worktree /absolute/project/root`.
Use the same Orca desktop profile as the agents. The command opens a
browser tab in that worktree and starts its worker if needed. If a
pre-Viewer worker is still running, finish its turns and let it exit
before opening the new tab.

The worktree opens the same MemOS Local Viewer used by other hosts.
Orca exposes four read-only views. There is no separate UI or database
migration. Existing hooks continue capturing turns independently of the tab.

- **Overview** shows all-time per-agent counts and recent activity.
- **Memories** filters stored writes by agent. Open a memory to inspect
  the original turn and follow its recall history for all readers or one.
- **Logs** filters by agent, writer, outcome, session or text across pages.
  Expand a recall to follow a retained source back to the original memory.
  The selected source is shown first, with other matches kept for context.
- **Analytics** shows readers in rows and writers in columns. A request
  counts once per distinct writer, including the reader on the diagonal.
  A request with several writers contributes to several cells but at most
  one cross-agent hit. Select a cell to inspect requests for that pair
  over all history or the past 7, 30 or 90 days.
- Active dashboards and the first list page refresh every five seconds
  and on focus. Background timers may be throttled by Orca.
- Writes come from stored traces. Recall events come from original
  `memos_search` turn-start logs. A hit means at least one result remained
  after filtering. A cross-agent hit means at least one retained source
  belonged to a different agent. Neither proves that the provider saw the
  entire snippet or used it in its answer.
- Expand an event to inspect the prompt, reply or matched source excerpts,
  scores and retrieval time. Missing sources are marked unavailable.
  Long text is shortened. The Viewer does not rerun historical searches.
- The read-only API binds to a random loopback port on demand. The tab
  receives a per-worker access token in its URL fragment and removes it
  from the address bar. Do not share the launch URL. Reopen with the
  command after the worker exits. Uninstall closes the managed Viewer
  and removes the unmodified launcher.

## Verify in native Chat

Open a new Codex Chat in a trusted test workspace. Ask for a random
release code for a named project without using tools. In a separate
Claude Code Chat in the same directory, ask for that project's code
without mentioning its value. Repeat with OpenCode as both the writer
and the reader. Use a different project name for each writer and check
the matched sources in the Viewer.
Run `npm run orca:status` and check for a single service in `auto` mode
for this workspace.

For scripted checks use `orca agent launch --worktree "path:$PWD" --surface chat --agent codex --prompt "..." --json`
from the test workspace and repeat with `--agent claude` and `--agent opencode`. Verify
`result.outcome.kind` is `structured` and `orca agent read orca_session_id:<sessionId> --json`
reports `kind` and `source` both equal to `chat`.

### OpenCode versions

Orca native Chat requires OpenCode 1.18.31 or later on the tested Mac.
OpenCode 1.18.31 uses `chat.message`, a model-facing message transform
and final assistant message events. OpenCode 2.6.6 uses the session
prompt and context hooks and successful execution events. Only the
final text of a completed turn is saved. An already-running OpenCode
server outside Orca lacks the workspace environment. In an Orca terminal
use `opencode run --standalone` with OpenCode 2 to start a local process.

## Uninstall and restore

```sh
npm run orca:uninstall
```

Finish active turns first. Uninstall stops auto-started workers and
removes the managed groups and the unmodified OpenCode plugin file. If the remaining configuration matches
the original, it restores the original bytes or removes a file that
did not exist before. Otherwise it keeps the newer settings. The
SQLite databases stay in place for the next install. Client-managed
trust records are left to the clients. Restart already-open chats to
refresh their configuration.

For a manual, separate test, use `node dist/adapters/orca/cli.js serve`
in an Orca terminal and the `config claude` and `config codex` subcommands
to print hook snippets. Manual services are stopped with Ctrl-C.

## Boundaries

- Terminals require `ORCA_WORKTREE_ID` and `ORCA_PANE_KEY`. Native Chat
  uses `ORCA_STRUCTURED_SESSION=1` and `ORCA_AGENT_SESSION_ID`. The adapter
  queries the bundled CLI in `/Applications/Orca.app` with `agent show`
  in the same desktop profile. A missing, remote or ambiguous session
  skips memory. The CLI lookup retries once on timeout
  (1.6 seconds per attempt), with the same Orca profile and session ID.
  A second timeout skips that hook. A missing submit prevents capture
  at Stop. No other workspace or terminal identifiers are used as a fallback.
- The worktree ID and canonical current directory select a private SQLite
  database and Unix socket. Different panes share that directory. Other
  working directories, including subdirectories, use different keys.
- Use a distinct private `MEMOS_ORCA_HOME` for each account. If omitted, the
  default is `~/.memos-orca`. No automatic account detection is implemented.
  The socket path must fit within 103 bytes.
- Pending turns are keyed by host and session. The adapter checks Claude's
  `prompt_id`, OpenCode's message ID or Codex's `turn_id` when pairing a reply. If both events omit
  IDs, only the latest pending prompt in that session can be paired.
  Unfinished prompts expire after one hour and are lost on service restart.
  No transcript files or tool outputs are ingested. Hook input is limited to
  512 KiB. Missing services and hook timeouts let the host continue.
- Local storage contains plain text. Recalled snippets become part of the receiving
  client's model input and can reach its provider. Use synthetic test data.
- Remote workspaces and automatic multi-account switching are outside this preview.
