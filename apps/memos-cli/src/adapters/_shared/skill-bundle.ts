import { readdir, readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { resourceRoot } from '../../runtime/paths.ts';

const skillNames = ['memos-memory', 'memos-space', 'memos-kb', 'memos-admin'] as const;
const templates = fileURLToPath(new URL('skills/', resourceRoot));

export async function skillBundle(root: string) {
  const writes: Array<{path: string; text: string}> = [];
  for (const name of skillNames) {
    const directory = join(templates, name);
    writes.push({ path: join(root, name, 'SKILL.md'), text: await readFile(join(directory, 'SKILL.md'), 'utf8') });
    const references = await readdir(join(directory, 'references'), { withFileTypes: true });
    for (const entry of references.sort((a, b) => a.name.localeCompare(b.name))) {
      if (!entry.isFile() || !entry.name.endsWith('.md')) continue;
      const relative = join('references', entry.name);
      writes.push({ path: join(root, name, relative), text: await readFile(join(directory, relative), 'utf8') });
    }
  }
  return writes;
}
