import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = { id: 'opencode-v1', agentId: 'opencode-v1', name: 'OpenCode v1', kind: 'extension', command: 'opencode', versions: ['1.19.5', '1.19.6'], skillPath: '.config/opencode/skills', retention: 'request-view', limitations: ["OpenCode v1 and v2 require separate configuration directories and databases."] };
