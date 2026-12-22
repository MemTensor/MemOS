# Changelog

Notable changes to `@memtensor/memos-local-plugin`. Maintained by hand;
for the full per-commit history use `git log` or the GitHub releases page.

## Index

- Unreleased — Sign in with ChatGPT in the Viewer and select models for
  summarization and skill evolution (#2617, #2708).

- Unreleased — Compare pre-MMR relevance when the recall filter times out
  or fails. Preserve diversity order and avoid injecting unanswered questions
  in place of matching facts. Keep user-supplied facts eligible when a
  request to remember them follows without punctuation and the assistant
  did not reply.

- Unreleased — Support DSH `0.3.0-rc.1` through `0.3.0-rc.4`. Automatic recall
  follows the current step's selected model after a switch and preserves
  request-series boundaries when adding memory context.

- Unreleased — Pin the packaged tsx runtime to the validated 4.21.0 so
  fresh DSH profile installs retain the reviewed esbuild 0.27.7 build policy.
  Verified a source-tarball installation and a real local-model memory
  write/recall/tool-search round trip on DSH 0.2.2-rc.5.

- Unreleased — Admit the five validated DSH `0.2.2-rc.1` through
  `0.2.2-rc.5` versions explicitly. Pin their fixtures to Cordis `4.1.0`
  with matching session codecs and validate plugin/host Cordis peers.
  Other unvalidated previews remain excluded from npm peer support. These
  changes have not been published to npm. Related PRs: #2614 and #2632.

- Unreleased — Admit DSH `0.1.7-rc.2`, `0.2.0-rc.2`, and `0.2.1-rc.2/rc.3`
  through explicit, bounded optional peer ranges; retain the `2.0.21` V4
  producer-owned message sources. Stop importing the moved `JsonValue` type
  from `dsh-tools`, align the development host stack to `0.2.1-rc.3`, and
  synchronize both package-manager lockfiles. Add an isolated compile/build/
  adapter-test matrix with an installable `0.1.0-rc.6` legacy baseline; the
  unavailable `0.1.0-rc.5` core packages are no longer advertised. npm `2.0.21`
  still has the old startup version restriction until a new release ships.
  Reinstall released packages instead of carrying hand-edited `dist/` patches.
- `2.0.16` (unreleased) — Add the out-of-tree DeepSeek Harness Cordis
  bundle with capture, six memory tools, DSH profile-aware storage, and one
  automatic recall for every accepted, non-empty direct-user turn. Same-turn
  re-entry is de-duplicated, while greetings and restored-session turns receive
  the same recall treatment as any other direct query. The bridge returns the
  query before its source-labeled `memos-local-memory` context, although other
  DSH context may appear between them. Automatic recall and explicit
  `memos_search` share one absolute deadline (`min(recallTimeoutMs, 3000)` ms;
  3,000 ms by default), and DSH retrieval filtering does not retry malformed
  JSON. Malformed output, provider failure, or a cancellable timeout returns
  the mechanical `safeCutoff` when ranked candidates exist; without candidates,
  recall injects nothing and the tool returns an empty result. A wholly
  non-cancellable provider hits the hard guard at the same effective budget:
  recall preserves the pre-step decision and `memos_search` returns an empty
  result marked `timedOut: true`. Relation/intent/episode routing followed by
  capture (including summary and embedding writes) runs in a per-session serial
  background queue. The next turn and `session/flush` never join prior
  background work, while session
  disposal detaches without joining; committed output becomes visible to later
  automatic recalls and tool calls. These policies are DSH-specific and leave
  OpenClaw and Hermes behavior unchanged. Clean Cordis disposal stops new
  memory work, closes the same-process
  Viewer/SSE server, attempts a bounded
  best-effort drain, and exits the plugin and Viewer with DSH; a second signal,
  crash, or expired shutdown budget can leave an unreplayed capture gap. The
  release also adds fail-open lifecycle handling, per-turn delegation to DSH's
  active model without duplicate credentials, capability-checked no-reasoning
  helper calls for bounded structured output, the existing MemOS HTTP/SSE
  Viewer on configurable port `18801` with enforced localhost/IPv4 loopback
  binding, fail-open Viewer startup with bounded recovery from a transient busy
  port, DSH-opted-in bounded Viewer SSE shutdown,
  Transformers.js 4.2 / ONNX Runtime 1.24.3 for crash-free macOS process exit,
  one-command temporary bootstrap of DSH's pinned `pnpm@11.7.0` when pnpm is
  absent without modifying the user's global package-manager installation,
  and [local installation guidance](./adapters/deepseek-harness/README.md).
- `2.0.6` (unreleased) — Documentation fix: clarify install path and stale
  directory names (#1540).
- `2.0.0-beta.1` — Complete end-to-end implementation: L1/L2/L3/Skill layers,
  three-tier retrieval, decision repair, crystallization, dual adapters,
  HTTP/SSE server, Vite viewer.
- `2.0.0-alpha.1` — Project skeleton, agent-contract layer, install.sh
  entrypoint, viewer directory layout.
