import { standardEvents } from '../_shared/hook-events.ts';
import type { AdapterProfile } from '../types.ts';

const minimumVersion = '2.8.1';

export const profile: AdapterProfile = {
  "id": "kimi-code",
  "agentId": "kimi-code",
  "name": "Kimi Code",
  "kind": "hook",
  "command": "kimi",
  "versions": [minimumVersion],
  minimumVersion,
  "skillPath": ".kimi-code/skills",
  "retention": "history",
  "limitations": [`Requires Kimi Code ${minimumVersion} or newer. Run Kimi Code and the local service on the same machine.`],
  "configPath": ".kimi-code/config.toml"
};

export const events = [...standardEvents, 'PreToolUse', 'PostToolUseFailure', 'Interrupt', 'StopFailure'];
