import { standardEvents } from '../_shared/hook-events.ts';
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
  "limitations": ["Grok Build captures conversations automatically. Memory reads require explicit MCP or CLI calls. Hooks do not fetch or inject memory."],
  "configPath": ".grok/hooks/memos-project-memory.json"
};

export const events = [...standardEvents, 'PreToolUse', 'PostToolUseFailure', 'SubagentStop'];
