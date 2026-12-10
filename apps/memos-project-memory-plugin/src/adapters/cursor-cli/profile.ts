import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "cursor-cli",
  "agentId": "cursor-cli",
  "name": "Cursor CLI",
  "kind": "hook",
  "command": "agent",
  "versions": [
    "2026.12.04-3564be9"
  ],
  "skillPath": ".cursor/skills",
  "retention": "history",
  "limitations": ["Enable transcripts in Cursor to allow complete conversation capture.", "beforeSubmitPrompt.additional_context injection was verified in 2026.12.04-3564be9; earlier versions are unverified.", "Pre-submit context must not exceed 10000 characters; the host discards the entire payload if exceeded."],
  "configPath": ".cursor/hooks.json"
};
