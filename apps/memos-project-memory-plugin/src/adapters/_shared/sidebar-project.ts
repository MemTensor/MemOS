import { codexProjectKey, isCodexProjectKey } from '../codex-cli/projects.ts';
import { appId, appPrefix } from '../antigravity-app/projects.ts';

export function sidebarAgent(agent: unknown) { return agent === 'codex-cli' || agent === appId; }
export function sidebarKey(agent: string, id: string) {
    if (agent === appId) return appPrefix + id;
    if (agent === 'codex-cli') return codexProjectKey(id);
    throw new Error('Unsupported sidebar project host');
}
export function sidebarProject(id: string) { return isCodexProjectKey(id) || id.startsWith(appPrefix); }
