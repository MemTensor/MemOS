import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "devin-cli",
  "agentId": "devin-cli",
  "name": "Devin CLI",
  "kind": "hook",
  "command": "devin",
  "versions": [
    "3000.12.57"
  ],
  "skillPath": ".config/devin/skills",
  "retention": "history",
  "limitations": ["Only host-provided session records are captured; full Agent replies may be unavailable."],
  "configPath": ".config/devin/config.json"
};

export const events = ['SessionStart', 'UserPromptSubmit', 'PostToolUse', 'Stop', 'SessionEnd', 'PostCompaction'];
