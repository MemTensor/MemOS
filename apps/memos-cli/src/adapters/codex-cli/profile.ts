import { standardEvents } from '../_shared/hook-events.ts';
import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "codex-cli",
  "agentId": "codex-cli",
  "name": "ChatGPT",
  "kind": "hook",
  "command": "codex",
  "versions": [
    "0.149.0"
  ],
  "skillPath": ".agents/skills",
  "retention": "history",
  "limitations": ["After installation or update, review and trust MemOS in ChatGPT under Settings → Hooks or Review hooks. In the codex command line, use /hooks. Then recheck authorization in the Viewer. MCP supplies the native MemOS tool; restart the session after installation or update."],
  "configPath": ".codex/hooks.json"
};

export const events = [...standardEvents, 'PreToolUse', 'PostCompact', 'Interrupt', 'SubagentStop'];
