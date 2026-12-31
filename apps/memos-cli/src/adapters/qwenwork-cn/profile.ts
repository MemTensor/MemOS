import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  id: 'qwenwork-cn', agentId: 'qwenwork-cn', name: '千问办公 (QwenWorkCN)', kind: 'hook',
  command: 'qwenwork', versions: ['2.3.4','2.4.7'], configPath: '.qwenworkcn/settings.json',
  skillPath: '.qwenworkcn/skills', retention: 'request-view',
  limitations: ['Supports the local OpenCode/Flash execution path in macOS Qianwen Office 2.3.4; pre-installation history is not backfilled. Skill installation is automatic unless the isolated account cannot be identified. Updates reuse the recorded directory. On 2.4.7 the bundled Qwen engine supplies shell identity via its session and prompt environment when QWEN_HOME is under .qwenworkcn. OpenCode workspace Bash and MemOS MCP require PreToolUse input replacement for one-use call identity.'],
};

export const events = ['SessionStart', 'UserPromptSubmit', 'PreToolUse', 'PostToolUse', 'PostToolUseFailure', 'Stop', 'SessionEnd'];
