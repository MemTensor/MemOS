import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "kimi-code",
  "agentId": "kimi-code",
  "name": "Kimi Code",
  "kind": "hook",
  "command": "kimi",
  "versions": [
    "2.6.2"
  ],
  "skillPath": ".kimi-code/skills",
  "retention": "history",
  "limitations": ["Supports newer Kimi Code versions. The local service and Agent must run on the same machine; direct remote-Agent integration is unavailable."],
  "configPath": ".kimi-code/config.toml"
};
