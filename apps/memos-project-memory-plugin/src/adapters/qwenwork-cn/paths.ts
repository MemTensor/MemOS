import { isAbsolute, join, relative, resolve } from 'node:path';
import { installPath } from '../_shared/install-files.ts';

/** The desktop's account-scoped directory query is internal IPC, not a public CLI API. */
export async function qwenworkSkills(home: string, directory?: string): Promise<string> {
  if (typeof directory !== 'string' || !directory.trim()) throw new Error('Specify the current Qianwen Office account personal Skill directory. It need not already exist; no prior Skill installation is required.');
  if (!isAbsolute(directory.trim()) || directory.includes('\0')) throw new Error('The personal Skill directory must be an absolute path supplied by Qianwen Office.');
  // Shared mode uses the same root for personal and bundled Skills; isolated mode uses identity roots.
  const path = resolve(directory.trim());
  const within = relative(await installPath(join(home, '.qwenworkcn')), await installPath(path));
  if (!/^(?:(?:identities\/[a-f0-9]{64}|identity-data\/v1\/[a-f0-9]{64}|v2\/[1-9][0-9]*\/identities\/(?:[a-f0-9]{64}|[a-z0-9]{16}))\/)?skills$/.test(within))
    throw new Error('The personal Skill directory does not match the current Qianwen Office account layout; confirm the target path in Qianwen Office.');
  return path;
}
