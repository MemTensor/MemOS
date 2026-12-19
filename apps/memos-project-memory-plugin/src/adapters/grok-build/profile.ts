import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "grok-build",
  "agentId": "grok-build",
  "name": "Grok Build",
  "kind": "hook",
  "command": "grok",
  "versions": [
    "1.0.92", "1.0.112", "2.0.21"
  ],
  "skillPath": ".grok/skills",
  "retention": "history",
  "limitations": ["UserPromptSubmit retrieves memory through the shared search module and emits additionalContext. Grok 1.0.92 discards allowing submit-hook output, so pre-model delivery still requires host support; emitting context alone does not verify injection."],
  "configPath": ".grok/hooks/memos-project-memory.json"
};
