import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "workbuddy",
  "agentId": "workbuddy",
  "name": "WorkBuddy desktop",
  "kind": "hook",
  "command": "workbuddy",
  "versions": ["5.3.14", "5.11.3"],
  "configPath": ".workbuddy/settings.json",
  "skillPath": ".workbuddy/skills",
  "retention": "history",
  "limitations": ["Supports the WorkBuddy macOS desktop app. Native memos uses the host Mods runtime; headless engine sessions require CBC_ENABLE_FUNCTION_HOOKS=true and process capability enabled."]
};
