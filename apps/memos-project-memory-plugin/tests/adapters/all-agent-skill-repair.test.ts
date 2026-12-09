import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { once } from 'node:events';
import { dirname, join, relative } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { profiles } from '../../src/adapters/registry.ts';
import { installAdapter, updateInstalledAdapters } from '../../src/adapters/installer.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { PluginService } from '../../src/server/service.ts';

const bundled = fileURLToPath(new URL('../../skills/', import.meta.url));
const names = ['memos-admin', 'memos-kb', 'memos-memory', 'memos-space'];
async function put(path: string, text: string) {
  await mkdir(dirname(path), { recursive: true });
  await writeFile(path, text);
}
async function files(root: string, directory = root): Promise<string[]> {
  const result: string[] = [];
  for (const entry of await readdir(directory, { withFileTypes: true })) {
    const path = join(directory, entry.name);
    if (entry.isDirectory()) result.push(...await files(root, path));
    else result.push(relative(root, path));
  }
  return result.sort();
}

for (const profile of profiles) {
  test(`${profile.id}: Viewer repair and deployment replace the complete MemOS Skill bundle`, async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-all-agent-repair-'));
    t.after(() => rm(home, { recursive: true, force: true }));
    const options = { home, cwd: home, ...(profile.id === 'qwenwork-cn'
      ? { skillDirectory: join(home, '.qwenworkcn/identities', 'a'.repeat(64), 'skills') } : {}) };
    const installed = await installAdapter(profile.id, options);
    const skillFiles = installed.files.filter(path => path.endsWith('.md'));
    const root = dirname(dirname(skillFiles.find(path => path.endsWith('/SKILL.md'))!));
    const other = join(root, 'unrelated-skill/SKILL.md');
    await put(other, 'keep unrelated Skill');

    async function contaminate() {
      // None of these retired files are recorded in the installation manifest.
      for (const name of ['memos', 'memos-cloud-server', 'memos-project-memory'])
        await put(join(root, name, 'SKILL.md'), 'retired Skill');
      for (const path of skillFiles) await writeFile(path, 'locally edited old Skill');
      await put(join(root, 'memos-memory/references/obsolete.md'), 'retired reference');
      await put(join(root, 'memos-space/create.mjs'), 'retired helper');
    }
    async function verify() {
      assert.deepEqual((await readdir(root)).filter(name => name === 'memos' || name.startsWith('memos-')).sort(), names);
      for (const name of names) {
        const actual = await files(join(root, name));
        assert.deepEqual(actual, await files(join(bundled, name)));
        for (const path of actual) assert.deepEqual(await readFile(join(root, name, path)), await readFile(join(bundled, name, path)));
      }
      assert.equal(await readFile(other, 'utf8'), 'keep unrelated Skill');
    }

    const service = new PluginService(join(home, 'plugin-data'), { home, codexRoots: [] });
    const server = createLocalServer(service);
    t.after(async () => {
      await new Promise<void>(resolve => server.close(() => resolve()));
      service.close();
    });
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');

    await contaminate();
    const response = await fetch(`http://127.0.0.1:${address.port}/api/adapters/${profile.id}/repair`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}',
    });
    const body = await response.json() as { installed?: boolean; error?: string };
    assert.equal(response.status, 200, body.error);
    assert.equal(body.installed, true);
    await verify();

    await contaminate();
    assert.deepEqual((await updateInstalledAdapters({ home })).map(({ id, status }) => ({ id, status })), [{ id: profile.id, status: 'updated' }]);
    await verify();
    assert.equal((await updateInstalledAdapters({ home }))[0]?.status, 'unchanged');
  });
}
