import { execFile, spawn } from 'node:child_process';
import { constants } from 'node:fs';
import { open } from 'node:fs/promises';
import { homedir } from 'node:os';
import { dirname, join } from 'node:path';
import { promisify } from 'node:util';
import { installPath } from '../_shared/install-files.ts';
import { object } from '../_shared/transcript.ts';

export interface HookAuthorization {
  status: 'active' | 'pending' | 'unknown';
  issues?: Array<{ eventName: string; reason: 'missing' | 'disabled' | 'untrusted' }>;
}
interface HookInventory {
  data: Array<{ cwd: string; hooks: Array<{ eventName: string; command?: string; sourcePath: string; enabled: boolean; trustStatus: string }>; errors?: unknown[] }>;
}

/** Read the native inventory without starting a conversation or changing trust. */
export function readHookInventory(executable: string, codexHome: string, cwd: string): Promise<HookInventory> {
  return new Promise((resolve, reject) => {
    const child = spawn(executable, ['app-server', '--stdio'], { cwd, env: { ...process.env, CODEX_HOME: codexHome }, stdio: ['pipe', 'pipe', 'ignore'] });
    let buffer = '', settled = false;
    const timer = setTimeout(() => finish(new Error('Codex Hook status query timed out')), 2500);
    function finish(error?: Error, result?: HookInventory) {
      if (settled) return;
      settled = true; clearTimeout(timer);
      child.stdin.end(); child.kill('SIGTERM');
      if (error) reject(error); else resolve(result!);
    }
    function send(value: unknown) { child.stdin.write(JSON.stringify(value) + '\n'); }
    child.on('error', () => finish(new Error('Cannot start the Codex Hook status query')));
    child.on('exit', () => finish(new Error('Codex Hook status query ended prematurely')));
    child.stdin.on('error', () => finish(new Error('Codex Hook status query connection was interrupted')));
    child.stdout.setEncoding('utf8');
    child.stdout.on('data', chunk => {
      if (settled) return;
      buffer += chunk;
      if (buffer.length > 1024 * 1024) return finish(new Error('Codex Hook status response is too large'));
      let end: number;
      while ((end = buffer.indexOf('\n')) >= 0) {
        const line = buffer.slice(0, end); buffer = buffer.slice(end + 1);
        let response: Record<string, unknown>;
        try { response = object(JSON.parse(line)); } catch { return finish(new Error('Invalid Codex Hook status response')); }
        if (response.id !== 1 && response.id !== 2) continue;
        if (response.error) return finish(new Error('Codex does not support or failed to complete the Hook status query'));
        if (response.id === 1) {
          send({ method: 'initialized', params: {} });
          send({ id: 2, method: 'hooks/list', params: { cwds: [cwd], forceReload: true } });
        } else {
          if (!Array.isArray(object(response.result).data)) return finish(new Error('Codex Hook status response lacks the list'));
          return finish(undefined, response.result as unknown as HookInventory);
        }
      }
    });
    send({ id: 1, method: 'initialize', params: { clientInfo: { name: 'memos_project_memory', version: '0.1.0' }, capabilities: { experimentalApi: true } } });
  });
}

export const codexAuthorization = {
  async inventory(codexHome: string, cwd: string): Promise<HookInventory> {
    let executable = 'codex';
    // The desktop may bundle a different version from the CLI on PATH.
    if (process.platform === 'darwin') {
      try {
        const { stdout } = await promisify(execFile)('ps', ['-axo', 'comm='], { timeout: 2500, maxBuffer: 1024 * 1024 });
        executable = stdout.split('\n').map(line => line.trim()).find(path => /\.app\/Contents\/MacOS\/codex$/.test(path)) ?? executable;
      } catch { /* Fall back to the installed CLI; a failed query stays unverified. */ }
    }
    return readHookInventory(executable, codexHome, cwd);
  },

  async check(options: { home?: string; cwd?: string } = {}): Promise<HookAuthorization> {
    try {
      const home = options.home ?? homedir();
      const file = await open(join(home, '.memos-project-memory/adapters/codex-cli.json'), constants.O_RDONLY | constants.O_NONBLOCK);
      let manifest;
      try {
        if (!(await file.stat()).isFile()) return { status: 'unknown' };
        manifest = object(JSON.parse(await file.readFile('utf8')));
      } finally { await file.close(); }
      if (typeof manifest.configPath !== 'string' || manifest.installed === false) return { status: 'unknown' };
      const expected = Object.entries(object(manifest.entries)).flatMap(([eventName, group]) =>
        (Array.isArray(object(group).hooks) ? object(group).hooks as unknown[] : []).map(handler => ({ eventName, command: object(handler).command })));
      if (!expected.length || expected.some(hook => typeof hook.command !== 'string')) return { status: 'unknown' };
      const configPath = await installPath(manifest.configPath);
      const result = await this.inventory(dirname(manifest.configPath), options.cwd ?? home);
      if (result.data.length !== 1 || !Array.isArray(result.data[0]?.hooks) || result.data[0]?.errors?.length) return { status: 'unknown' };
      const own: HookInventory['data'][number]['hooks'] = [];
      for (const hook of result.data[0].hooks) if (typeof hook.sourcePath === 'string' && await installPath(hook.sourcePath) === configPath) own.push(hook);
      const normalized = (event: string) => event.replace(/[^a-z]/gi, '').toLowerCase();
      const issues: NonNullable<HookAuthorization['issues']> = [];
      for (const definition of expected) {
        const matches = own.filter(hook => typeof hook.eventName === 'string'
          && normalized(hook.eventName) === normalized(definition.eventName) && hook.command === definition.command);
        if (matches.some(hook => hook.enabled === true && ['trusted', 'managed'].includes(hook.trustStatus))) continue;
        const reason = !matches.length ? 'missing' : !matches.some(hook => hook.enabled === true) ? 'disabled' : 'untrusted';
        issues.push({eventName: definition.eventName, reason});
      }
      return issues.length ? { status: 'pending', issues } : { status: 'active' };
    } catch { return { status: 'unknown' }; }
  },
};
