import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = {
  id: 'qwenwork-cn', agentId: 'qwenwork-cn', name: '千问办公 (QwenWorkCN)', kind: 'hook',
  command: 'qwenwork', versions: ['2.3.4'], configPath: '.qwenworkcn/settings.json',
  skillPath: '.qwenworkcn/identities', retention: 'request-view',
  limitations: ['Supports the local OpenCode/Flash execution path in macOS Qianwen Office 2.3.4; pre-installation history is not backfilled. First installation requires the current account personal Skill target path; the directory need not already exist. Updates retain installation records. Real-conversation compatibility is unverified.'],
};
