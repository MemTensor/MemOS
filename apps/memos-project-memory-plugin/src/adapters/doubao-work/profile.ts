import type { AdapterProfile } from '../types.ts';

export const profile: AdapterProfile = {
  id: 'doubao-work', agentId: 'doubao-work', name: '豆包工作', kind: 'native-skill',
  command: 'DoubaoWork', versions: ['2.38.3'], skillPath: 'DoubaoWork/skills', retention: 'history',
  limitations: ['Use the MemOS Skill in a project session in macOS local computer mode.'],
};
