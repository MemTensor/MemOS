import type { AdapterProfile } from '../types.ts';
export const cursorCutoverDate = '2026.12.04';
export const profile: AdapterProfile = {
  "id": "cursor-cli",
  "agentId": "cursor-cli",
  "name": "Cursor CLI",
  "kind": "hook",
  "command": "agent",
  "versions": [],
  "skillPath": ".cursor/skills",
  "retention": "history",
  "limitations": [`Legacy Cursor CLI only, before ${cursorCutoverDate}. Newer builds use Grok Build. MemOS shell commands require interactive beforeSubmitPrompt and a distinct tool generation ID.`, "Enable transcripts in Cursor to allow complete conversation capture.", "Pre-submit context must not exceed 10000 characters; the host discards the entire payload if exceeded."],
  "configPath": ".cursor/hooks.json"
};

export const cursorMcpEvent = 'beforeMCPExecution';
export const events = ['sessionStart', 'sessionEnd', 'beforeSubmitPrompt', 'preToolUse', cursorMcpEvent, 'afterShellExecution', 'postToolUse', 'postToolUseFailure', 'afterAgentResponse', 'stop', 'preCompact', 'subagentStart', 'subagentStop'];
