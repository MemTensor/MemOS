import { join } from 'node:path';
import { homedir } from 'node:os';
import { primePaths } from './sessions.ts';
import { skillBundle } from '../_shared/skill-bundle.ts';

import { readText, skillRoot, digest, type InstallPlan } from '../_shared/install-files.ts';

// Prime filters stdio environments. References are resolved separately by each kernel.
export function primeMcpServer(server: { command: string; args: string[] }) {
  return { ...server, type: 'stdio', env: {
    RLM_SESSION_ID: { env: 'RLM_SESSION_ID' },
    PRIME_AGENT_SESSION_DIR: { env: 'PRIME_AGENT_SESSION_DIR' },
  } };
}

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
    'Restart Prime Agent or run /reload to load the project memory Skills, then continue using the terminal as usual.',
    'Keep the local plugin service running. Unbound projects automatically create and bind a Space, backfill history according to settings, and upload complete turns after they finish.',
  ] };
}
