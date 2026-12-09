import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, readdir, rm } from 'node:fs/promises';
import { join, dirname } from 'node:path';
import { fileURLToPath } from 'node:url';
import { tmpdir } from 'node:os';
import { installAdapter, uninstallAdapter } from '../../src/adapters/installer.ts';
import { profiles } from '../../src/adapters/registry.ts';

const root = fileURLToPath(new URL('../../', import.meta.url));
const skills = ['memos-admin', 'memos-kb', 'memos-memory', 'memos-space'];
async function fixture(t: test.TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'pm-skill-install-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  return { home, cwd: home };
}

test('All adapters install the four formal Skills, their references and unified commands', async t => {
  for (const profile of profiles) {
    const options = await fixture(t);
    const installOptions = { ...options, ...(profile.id === 'qwenwork-cn' ? { skillDirectory: join(options.home, '.qwenworkcn/identities', 'a'.repeat(64), 'skills') } : {}) };
    const result = await installAdapter(profile.id, installOptions);
    const entries = result.files.filter(path => path.endsWith('/SKILL.md'));
    assert.deepEqual(entries.map(path => /\/(memos-[^/]+)\/SKILL.md$/.exec(path)![1]).sort(), skills, profile.id);
    for (const skill of skills) {
      const entry = entries.find(path => path.endsWith(`/${skill}/SKILL.md`))!;
      const text = await readFile(entry, 'utf8');
      assert.match(text, new RegExp(`^name: ${skill}$`, 'm'));
      assert.doesNotMatch(text, /\{\{project_(?:search|create)\}\}/);
      const bundled = join(root, 'skills', skill, 'references');
      const installed = join(dirname(entry), 'references');
      const names = (await readdir(bundled)).filter(name => name.endsWith('.md')).sort();
      assert.ok(names.length, `${skill} has reference documents`);
      assert.deepEqual((await readdir(installed)).sort(), names);
      for (const name of names) {
        assert.ok(result.files.includes(join(installed, name)));
        assert.equal(await readFile(join(installed, name), 'utf8'), await readFile(join(bundled, name), 'utf8'));
      }
      assert.doesNotMatch(text, /memos-pm|skill-runner|(?:search|create)\.mjs/);
      if (skill === 'memos-space') {
        for (const command of ['list', 'create', 'bind', 'unbind']) assert.ok(text.includes(`memos space ${command}`));
      }
      if (skill === 'memos-memory') assert.match(text, /memos search/);
    }
    await uninstallAdapter(profile.id, installOptions);
    for (const path of result.files.filter(path => path.endsWith('.md') || /\.(?:mjs|js|ts)$/.test(path))) await assert.rejects(readFile(path), { code: 'ENOENT' }, `${profile.id}: ${path}`);
  }
});
