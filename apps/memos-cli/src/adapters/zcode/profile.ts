import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "zcode",
  "agentId": "zcode",
  "name": "ZCode",
  "kind": "hook",
  "command": "zcode",
  "versions": [
    "3.18.2"
  ],
  "skillPath": ".zcode/skills",
  "retention": "history",
  "limitations": ["Use the ZCode desktop integration."],
  "configPath": ".zcode/cli/config.json"
};

export const events = ['SessionStart', 'UserPromptSubmit', 'PostToolUse', 'PostToolUseFailure', 'Stop'];
