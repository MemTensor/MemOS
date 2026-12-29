import { execFile } from 'node:child_process';
import { homedir, userInfo } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';

const run = promisify(execFile);
export type CodexHostSource = 'chatgpt' | 'desktop' | 'cli';
interface Candidate { executable: string; source: CodexHostSource }

// Process names are only a priority hint. Never execute an arbitrary path from ps.
export async function selectCodexHost(
  bundles: Candidate[], running: string[], version: (executable: string) => Promise<string>,
) {
  const active = (host: Candidate) => running.includes(host.executable);
  const candidates: Candidate[] = [
    ...bundles.filter(active), { executable: 'codex', source: 'cli' }, ...bundles.filter(host => !active(host)),
  ];
  let failure: unknown;
  for (const host of candidates) {
    try {
      return { ...host, version: await version(host.executable) };
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== 'ENOENT') failure ??= error;
    }
  }
  if (failure) throw failure;
}

export const codexHost = {
  async resolve(home = homedir(), platform = process.platform) {
    const bundles: Candidate[] = [];
    let running: string[] = [];
    if (platform === 'darwin') {
      // An alternate profile must not inherit the signed-in user's desktop session.
      const local = home === userInfo().homedir;
      const roots = local ? ['/Applications', join(home, 'Applications')] : [join(home, 'Applications')];
      for (const root of roots) {
        bundles.push(
          { source: 'chatgpt', executable: join(root, 'ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex') },
          { source: 'desktop', executable: join(root, 'Codex.app/Contents/Resources/codex') },
        );
      }
      if (local) {
        try {
          const { stdout } = await run('/bin/ps', ['-U', String(process.getuid!()), '-o', 'comm='], { timeout: 1500, maxBuffer: 1024 * 1024 });
          running = stdout.split('\n').map(line => line.trim());
        } catch { /* Still probe PATH and installed bundles if process inspection is unavailable. */ }
      }
    }
    return selectCodexHost(bundles, running, async executable => {
      const { stdout, stderr } = await run(executable, ['--version'], { timeout: 2500, maxBuffer: 8192 });
      return (stdout || stderr).trim().split('\n')[0] ?? '';
    });
  },
};
