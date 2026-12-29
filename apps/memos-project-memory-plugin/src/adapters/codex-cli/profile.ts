import type { AdapterProfile } from '../types.ts';

export const codexHookMessages: Readonly<Record<string, string>> = {
  SessionStart: 'MemOS CLI · Loading project context',
  UserPromptSubmit: 'MemOS CLI · Recalling relevant memories',
  PreToolUse: 'MemOS CLI · Linking commands to the current turn',
  PostToolUse: 'MemOS CLI · Recording tool calls and results',
  PreCompact: 'MemOS CLI · Saving context before compaction',
  PostCompact: 'MemOS CLI · Updating context after compaction',
  SubagentStop: 'MemOS CLI · Recording subagent activity',
  Interrupt: 'MemOS CLI · Saving interrupted conversation',
  Stop: 'MemOS CLI · Recording assistant response',
  SessionEnd: 'MemOS CLI · Finalizing session history',
};

export const codexHookGuidance = 'In ChatGPT, open Settings → Hooks or Review hooks and select User configuration. In the Codex terminal, use /hooks. Check each command labeled “MemOS CLI ·” before you trust and enable it. Recheck authorization in the Viewer and start a new session.';

export const profile: AdapterProfile = {
  "id": "codex-cli",
  "agentId": "codex-cli",
  "name": "ChatGPT",
  "kind": "hook",
  "command": "codex",
  "versions": [
    "0.149.0"
  ],
  "skillPath": ".agents/skills",
  "retention": "history",
  "limitations": [codexHookGuidance],
  "configPath": ".codex/hooks.json"
};
