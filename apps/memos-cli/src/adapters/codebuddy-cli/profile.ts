import { standardEvents } from '../_shared/hook-events.ts';
import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "codebuddy-cli",
  "agentId": "codebuddy-cli",
  "name": "CodeBuddy Code CLI",
  "kind": "hook",
  "command": "codebuddy",
  "versions": [
    "2.184.0"
  ],
  "skillPath": ".codebuddy/skills",
  "retention": "history",
  "limitations": ["Windows users must install Git Bash before running integration commands."],
  "configPath": ".codebuddy/settings.json"
};

export const events = [...standardEvents, 'PostToolUseFailure', 'PostCompact'];
