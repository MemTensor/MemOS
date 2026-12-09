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
  "sessionStartBlocking": true,
  "limitations": ["安装或更新后，在 Codex Desktop 的 Settings → Hooks 或 Review hooks 中审核并信任 MemOS；CLI 使用 /hooks。完成后在 Viewer 重新检查授权。"],
  "configPath": ".codex/hooks.json"
};
