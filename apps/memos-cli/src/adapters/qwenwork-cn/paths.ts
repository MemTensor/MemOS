import { lstat, readdir } from 'node:fs/promises';
import { isAbsolute, join, relative, resolve, sep } from 'node:path';
import { installPath } from '../_shared/install-files.ts';

const identityPrefix = /^(?:(?:identities|identity-data\/v1)\/[a-f0-9]{64}|v2\/[1-9][0-9]*\/identities\/(?:[a-f0-9]{64}|[a-z0-9]{16}))(?=\/|$)/;
const accountRequired = 'Cannot identify the current QwenWork account. Specify its personal Skill directory in Viewer.';

function sdkRelative(sdk: string, path: string): string {
  return relative(sdk, path).split(sep).join('/');
}

async function inspect(path: string) {
  return lstat(path).catch(error => {
    if (error.code !== 'ENOENT') throw error;
  });
}

// Account data can coexist with default Skills. Check only known layout levels,
// never follow account links or choose a user from the directories on disk.
async function checkAccounts(root: string, defaultExists: boolean, versioned = false): Promise<void> {
  const marker = await inspect(root);
  if (!marker) return;
  if (!defaultExists || !marker.isDirectory()) throw new Error(accountRequired);
  for (const entry of await readdir(root, { withFileTypes: true })) {
    if (entry.isSymbolicLink()) throw new Error(accountRequired);
    if (!entry.isDirectory()) continue;
    const account = join(root, entry.name);
    if (versioned) await checkAccounts(join(account, 'identities'), defaultExists);
    else if (await inspect(join(account, 'skills'))) throw new Error(accountRequired);
  }
}

async function automaticDirectory(sdk: string): Promise<string> {
  // Only a runtime path scoped to this SDK can identify an account. Old account
  // folders can survive sign-out, and bundled skills can exist in both modes.
  const runtime = process.env.QWEN_HOME;
  if (runtime && isAbsolute(runtime)) {
    const root = sdkRelative(sdk, runtime).match(identityPrefix)?.[0];
    if (root) return join(sdk, root, 'skills');
  }
  const fallback = join(sdk, 'skills');
  const defaultExists = (await inspect(fallback))?.isDirectory() === true;
  if ((await inspect(join(sdk, 'identity-data')))?.isSymbolicLink()) throw new Error(accountRequired);
  await checkAccounts(join(sdk, 'identities'), defaultExists);
  await checkAccounts(join(sdk, 'identity-data/v1'), defaultExists);
  await checkAccounts(join(sdk, 'v2'), defaultExists, true);
  return fallback;
}

export async function qwenworkSkills(home: string, directory?: string): Promise<string> {
  const sdk = join(home, '.qwenworkcn');
  const target = directory === undefined ? await automaticDirectory(sdk) : directory;
  if (typeof target !== 'string' || !isAbsolute(target.trim()) || target.includes('\0'))
    throw new Error('The personal Skill directory must be an absolute path supplied by Qianwen Office.');
  const path = resolve(target.trim());
  const within = sdkRelative(await installPath(sdk), await installPath(path));
  const identity = within.match(identityPrefix)?.[0];
  if (within !== 'skills' && (!identity || within !== identity + '/skills'))
    throw new Error('The personal Skill directory does not match the current Qianwen Office account layout; confirm the target path in Qianwen Office.');
  if (directory === undefined && within !== sdkRelative(sdk, path)) throw new Error(accountRequired);
  return path;
}
