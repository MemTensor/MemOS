import type { AdapterProfile } from '../types.ts';

export const profile: AdapterProfile = {
  id: 'doubao-work', agentId: 'doubao-work', name: '豆包工作', kind: 'native-skill',
  command: 'DoubaoWork', versions: ['2.38.3', '2.38.25', '2.41.13'], skillPath: 'DoubaoWork/skills', retention: 'history',
  limitations: ['Use local computer mode on macOS. The installed Skills use the bundled CLI.'],
};
