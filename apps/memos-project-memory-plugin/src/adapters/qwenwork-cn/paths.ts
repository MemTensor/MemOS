import { isAbsolute, join, relative, resolve } from 'node:path';
import { installPath } from '../_shared/install-files.ts';

/** The desktop's account-scoped directory query is internal IPC, not a public CLI API. */
export async function qwenworkSkills(home: string, directory?: string): Promise<string> {
  if (typeof directory !== 'string' || !directory.trim()) throw new Error('请指定千问办公当前账号的个人 Skill 目录。目录可以尚不存在，无需先安装其他 Skill。');
  if (!isAbsolute(directory.trim()) || directory.includes('\0')) throw new Error('个人 Skill 目录必须是千问办公提供的绝对路径。');
  // Shared mode uses the same root for personal and bundled Skills; isolated mode uses identity roots.
  const path = resolve(directory.trim());
  const within = relative(await installPath(join(home, '.qwenworkcn')), await installPath(path));
  if (!/^(?:(?:identities\/[a-f0-9]{64}|identity-data\/v1\/[a-f0-9]{64}|v2\/[1-9][0-9]*\/identities\/(?:[a-f0-9]{64}|[a-z0-9]{16}))\/)?skills$/.test(within))
    throw new Error('个人 Skill 目录不符合当前千问办公的账号目录格式，请从千问办公确认目标路径。');
  return path;
}
