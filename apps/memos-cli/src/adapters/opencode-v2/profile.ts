import type { AdapterProfile } from '../types.ts';
export const profile: AdapterProfile = { id: 'opencode-v2', agentId: 'opencode-v2', name: 'OpenCode v2', kind: 'extension', command: 'opencode', versions: ['2.0.26', '2.3.2'], skillPath: '.config/opencode/skills', retention: 'request-view', limitations: ["OpenCode v1 and v2 require separate configuration directories and databases."] };
