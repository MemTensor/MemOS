import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "antigravity-cli",
  "agentId": "antigravity-cli",
  "name": "Antigravity CLI",
  "kind": "hook",
  "command": "agy",
  "versions": [
    "1.5.7"
  ],
  "skillPath": ".gemini/config/skills",
  "retention": "history",
  "limitations": ["Creating a Space in conversation requires a native turn_id from PreInvocation or a verifiable user record ID in the exact transcriptPath. The current turn is not guessed without source evidence.", "Shell commands require an explicit matching turn ID on PreToolUse. A step index cannot identify a user turn."],
  "configPath": ".gemini/config/hooks.json"
};

export const events = ['SessionStart', 'PreInvocation', 'PostInvocation', 'PreToolUse', 'PostToolUse', 'Stop'];
