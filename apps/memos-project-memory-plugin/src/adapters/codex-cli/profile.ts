import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "codex-cli",
  "agentId": "codex-cli",
  "name": "Codex CLI",
  "kind": "hook",
  "command": "codex",
  "versions": [
    "0.149.0"
  ],
  "skillPath": ".agents/skills",
  "retention": "history",
  "limitations": ["After installation or update, review and trust MemOS in Codex Desktop Settings → Hooks or Review hooks; use /hooks in the CLI. Then recheck authorization in the Viewer. MCP supplies the native MemOS tool; restart the session after installation or update."],
  "configPath": ".codex/hooks.json"
};
