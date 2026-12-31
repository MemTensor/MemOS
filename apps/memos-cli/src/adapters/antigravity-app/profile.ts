import type { AdapterProfile } from '../types.ts';
import { appId } from './projects.ts';

export const profile: AdapterProfile = {
  id: appId, agentId: appId, name: 'Antigravity App', kind: 'hook', command: 'Antigravity',
  versions: ['2.43.1'], configPath: '.gemini/config/hooks.json', skillPath: '.gemini/config/skills',
  retention: 'history', limitations: ['Each desktop sidebar project has independent Space bindings. Unassigned conversations have no project memory.'],
};

export const events = ['SessionStart','PreInvocation','Stop'];
