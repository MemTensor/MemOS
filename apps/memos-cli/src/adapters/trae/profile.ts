import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "trae",
  "agentId": "trae",
  "name": "TRAE CN desktop",
  "kind": "hook",
  "command": "trae",
  "versions": [],
  "skillPath": ".trae-cn/skills",
  "retention": "history",
  "limitations": ["Supports the TRAE China desktop app, not TRAE CLI.", "Only host-provided session records are captured; the full conversation may be unavailable."],
  "configPath": ".trae-cn/hooks.json"
};

export const events = ['SessionStart', 'UserPromptSubmit', 'PostToolUse', 'Stop', 'Notification'];
