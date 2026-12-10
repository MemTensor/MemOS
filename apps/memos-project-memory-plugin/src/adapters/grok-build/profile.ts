import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "grok-build",
  "agentId": "grok-build",
  "name": "Grok Build",
  "kind": "hook",
  "command": "grok",
  "versions": [
    "1.0.92"
  ],
  "skillPath": ".grok/skills",
  "retention": "history",
  "limitations": ["Verified in 1.0.92: the allow branch of UserPromptSubmit does not consume context output. Automatic pre-model recall injection is unavailable; use the project memory Skill for proactive retrieval."],
  "configPath": ".grok/hooks/memos-project-memory.json"
};
