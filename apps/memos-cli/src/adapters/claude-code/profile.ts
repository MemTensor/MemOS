import { standardEvents } from '../_shared/hook-events.ts';
import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "claude-code",
  "agentId": "claude-code",
  "name": "Claude Code",
  "kind": "hook",
  "command": "claude",
  "versions": [
    "2.1.325"
  ],
  "skillPath": ".claude/skills",
  "retention": "history",
  "limitations": [],
  "configPath": ".claude/settings.json"
};

export const claudeBatchEvent = 'PostToolBatch';
export const events = [...standardEvents, 'PreToolUse', 'PostToolUseFailure', claudeBatchEvent, 'SubagentStop'];
