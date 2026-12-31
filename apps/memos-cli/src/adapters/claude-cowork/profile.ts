import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import type { AdapterProfile } from '../types.ts';

export { projects } from './projects.ts';
export { prepare, pluginEnabled, preToolMatcher } from './install.ts';
export { mcpIdentity } from './mcp.ts';
export { sources, history } from './capture.ts';

const id = 'claude-cowork';
const directory = '.memos-project-memory/plugins/' + id;
export const profile: AdapterProfile = {
  id, agentId: id, name: 'Claude Cowork', kind: 'hook', command: 'Claude',
  versions: [], retention: 'history',
  configPath: directory + '/hooks/hooks.json',
  skillPath: directory + '/skills',
  limitations: ['macOS. Installs for the active local Cowork account. Only single-folder projects can be bound.'],
};

export const mcpTarget = {path: directory + '/.mcp.json', keys: ['mcpServers', 'memos']};
export const events = ['SessionStart', 'UserPromptSubmit', 'PreToolUse', 'Stop', 'SessionEnd'];

export async function detect() {
  if (process.platform === 'darwin') {
    try {
      const {stdout} = await promisify(execFile)('plutil', ['-extract', 'CFBundleShortVersionString', 'raw',
        '/Applications/Claude.app/Contents/Info.plist']);
      return {detected: !!stdout.trim(), version: stdout.trim() || null};
    } catch { /* Desktop is optional. */ }
  }
  return {detected: false, version: null};
}
