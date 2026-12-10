import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "copilot-cli",
  "agentId": "copilot-cli",
  "name": "GitHub Copilot CLI",
  "kind": "hook",
  "command": "copilot",
  "versions": [
    "1.0.112"
  ],
  "skillPath": ".copilot/skills",
  "retention": "history",
  "limitations": ["Some versions may not inject project memory automatically; use the project memory Skill for proactive retrieval when needed."],
  "configPath": ".copilot/hooks/memos-project-memory.json"
};
