# Prime Agent 0.10.5

Install or update the Prime Agent integration in Viewer. Restart Prime Agent
or run `/reload` to load the MemOS Skills. If you updated the MCP configuration,
restart Prime Agent.

## Find project memories

Ask Prime Agent to search for a decision or run `memos search` from the shell
inside an active Prime session. Prime retrieves memories on demand. If MemOS
cannot identify the current turn, start a new turn in the project and try again.

## Capture and upload

Keep the local MemOS service running for background capture. Capture starts
when you connect Prime Agent, even if the project has no bound Space.

- **Before your first conversation**, check the history upload settings and
  bind an existing Space if you plan to use one. MemOS may create a Space
  automatically for an unbound project.
- **When you bind a Space**, MemOS may automatically upload earlier conversations
  within the configured history range. By default, this covers up to 1,000
  complete turns from the past 7 days.
- **To stop local capture**, uninstall the Prime Agent integration in Viewer.
  Unbinding a Space stops uploads to that Space but leaves local capture active.
  A later session may create another Space.

## Troubleshooting

**A conversation is missing.** By default, MemOS looks in
`~/.prime/agent/sessions`. If you set `PRIME_AGENT_CODING_AGENT_DIR` or
`PRIME_AGENT_SESSION_DIR`, start the MemOS service with the same settings.
A custom `--session-dir` outside the configured location will not be discovered.

**A turn is still pending.** MemOS waits for complete tool results and for
Prime to report that the session is idle. Closing the terminal alone does
not confirm completion. If you used `--print` without the Prime daemon,
open the interactive terminal to start the daemon. MemOS retries automatically.
