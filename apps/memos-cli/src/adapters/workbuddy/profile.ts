import { standardEvents } from '../_shared/hook-events.ts';
import type { AdapterProfile } from '../types.ts';

const minimumVersion = '5.13.1';
export const workBuddyRequirement = `WorkBuddy desktop ${minimumVersion} or newer is required.`;

export const profile: AdapterProfile = {
  "id": "workbuddy",
  "agentId": "workbuddy",
  "name": "WorkBuddy desktop",
  "kind": "hook",
  "command": "workbuddy",
  "versions": [minimumVersion],
  minimumVersion,
  "configPath": ".workbuddy/settings.json",
  "skillPath": ".workbuddy/skills",
  "retention": "history",
  "limitations": [`Supports WorkBuddy desktop ${minimumVersion} or newer on macOS. Native memos uses the host Mods runtime; headless engine sessions require CBC_ENABLE_FUNCTION_HOOKS=true and process capability enabled.`]
};

export const events = [...standardEvents, 'PreToolUse', 'PostToolUseFailure', 'SubagentStop', 'FinalStop'];
