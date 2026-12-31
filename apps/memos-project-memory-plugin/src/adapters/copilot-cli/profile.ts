import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  "id": "copilot-cli",
  "agentId": "copilot-cli",
  "name": "GitHub Copilot CLI",
  "kind": "hook",
  "command": "copilot",
  "versions": [
    "1.0.112", "1.0.114"
  ],
  "skillPath": ".copilot/skills",
  "retention": "history",
  "limitations": ["Enable native extensions (Copilot --experimental) for the native memos tool and private MCP identity. Project extensions in prompt mode additionally require the host prompt-mode opt-in; the user-scoped installed extension loads across projects."],
  "configPath": ".copilot/hooks/memos-project-memory.json"
};

export const events = ['sessionStart', 'userPromptTransformed', 'postToolUse', 'postToolUseFailure', 'agentStop', 'sessionEnd'];
