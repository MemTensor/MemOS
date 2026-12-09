import { join } from 'node:path';
import { homedir } from 'node:os';
import { primePaths } from './sessions.ts';
import { skillBundle } from '../_shared/skill-bundle.ts';

import { readText, skillRoot, digest, type InstallPlan } from '../_shared/install-files.ts';
/** Native Skill installation; migrate only files owned by the old RPC installer. */
export async function preparePrime(options: { home?: string } = {}): Promise<InstallPlan> {
  const home = options.home ?? homedir();
  const manifestPath = join(home, '.memos-project-memory/adapters/prime-agent.json');
  const previous = JSON.parse(await readText(manifestPath) ?? '{"files":[]}') as Record<string, unknown>;
  const skills = skillRoot(previous, join(primePaths(options.home).agent, 'skills'));
  const writes = await skillBundle(skills);
  return { id: 'prime-agent', path: manifestPath, previous,
    manifest: { installed: true, files: writes.map(item => ({ path: item.path, hash: digest(item.text) })) },
    writes, configs: [], instructions: [
    '请重新启动 Prime Agent 或执行 /reload 加载项目记忆 Skill，按原来的终端方式对话即可。',
    '在 Viewer 中绑定当前 Prime Agent 项目与 Space，并保持本地插件服务运行；本轮结束且原生轨迹完整后自动上传。',
  ] };
}
