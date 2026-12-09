import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { dirname, join } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { installAdapter, updateInstalledAdapters } from '../../src/adapters/installer.ts';

const names = ['memos-admin', 'memos-kb', 'memos-memory', 'memos-space'];
const bundled = fileURLToPath(new URL('../../skills/', import.meta.url));
async function fixture(t: test.TestContext) {
  const home = await fs.mkdtemp(join(tmpdir(), 'pm-skill-replacement-'));
  t.after(() => fs.rm(home, { recursive: true, force: true }));
  await installAdapter('codex-cli', { home });
  return { home, root: join(home, '.agents/skills') };
}
async function put(path: string, text: string | Buffer) { await fs.mkdir(dirname(path), { recursive: true }); await fs.writeFile(path, text); }
async function memosEntries(root: string) { return (await fs.readdir(root)).filter(name => name === 'memos' || name.startsWith('memos-')).sort(); }

test('repair fully replaces the four Skills and removes unrecorded legacy Skills and extra files', async t => {
  const f = await fixture(t);
  await put(join(f.root, 'memos-cloud-server/SKILL.md'), 'old standalone cloud Skill');
  await put(join(f.root, 'memos-cloud-server/__pycache__/old.pyc'), Buffer.from([0xff, 0, 0x80]));
  await put(join(f.root, 'memos-memory/SKILL.md'), 'edited old current Skill');
  await put(join(f.root, 'memos-memory/references/stale.md'), 'unrecorded reference');
  await put(join(f.root, 'memos-space/old-helper.py'), 'obsolete helper');
  await put(join(f.root, 'other-skill/SKILL.md'), 'unrelated user Skill');
  await installAdapter('codex-cli', { home: f.home });
  assert.deepEqual(await memosEntries(f.root), names);
  assert.equal(await fs.readFile(join(f.root, 'other-skill/SKILL.md'), 'utf8'), 'unrelated user Skill');
  for (const name of names) {
    assert.equal(await fs.readFile(join(f.root, name, 'SKILL.md'), 'utf8'), await fs.readFile(join(bundled, name, 'SKILL.md'), 'utf8'));
    assert.deepEqual((await fs.readdir(join(f.root, name, 'references'))).sort(), (await fs.readdir(join(bundled, name, 'references'))).sort());
  }
  await assert.rejects(fs.stat(join(f.root, 'memos-space/old-helper.py')), { code: 'ENOENT' });
  assert.equal((await updateInstalledAdapters({ home: f.home }))[0]?.status, 'unchanged');
});

test('repair removes stale Codex discovery copies without following Skill symlinks', async t => {
  const f = await fixture(t), alternate = join(f.home, '.codex/skills'), outside = join(f.home, 'outside');
  await put(join(outside, 'SKILL.md'), 'outside target');
  await fs.symlink(outside, join(f.root, 'memos-cloud-server'));
  await fs.rm(join(f.root, 'memos-space'), { recursive: true });
  await fs.symlink(outside, join(f.root, 'memos-space'));
  await put(join(alternate, 'memos-cloud-server/SKILL.md'), 'old duplicate');
  await put(join(alternate, 'memos-space/SKILL.md'), 'old duplicate formal Skill');
  await put(join(alternate, 'other-skill/SKILL.md'), 'unrelated alternative');
  await installAdapter('codex-cli', { home: f.home });
  assert.deepEqual(await memosEntries(f.root), names);
  assert.deepEqual(await memosEntries(alternate), []);
  assert.equal((await fs.lstat(join(f.root, 'memos-space'))).isDirectory(), true);
  assert.equal(await fs.readFile(join(outside, 'SKILL.md'), 'utf8'), 'outside target');
  assert.equal(await fs.readFile(join(alternate, 'other-skill/SKILL.md'), 'utf8'), 'unrelated alternative');
});

test('a failed repair restores edited Skills, retired directories and binary files with the old manifest', async t => {
  const f = await fixture(t), manifest = join(f.home, '.memos-project-memory/adapters/codex-cli.json');
  const before = await fs.readFile(manifest, 'utf8');
  const binary = Buffer.from([0xff, 0, 0x80]);
  await put(join(f.root, 'memos-cloud-server/SKILL.md'), 'legacy');
  await put(join(f.root, 'memos-cloud-server/cache.pyc'), binary);
  await put(join(f.root, 'memos-memory/SKILL.md'), 'local old edits');
  const rename = fs.rename;
  const manifestTarget = await fs.realpath(manifest);
  let injected = false;
  const mock = t.mock.method(fs, 'rename', async (from: Parameters<typeof fs.rename>[0], to: Parameters<typeof fs.rename>[1]) => {
    if (String(to) === manifestTarget && !injected) { injected = true; throw new Error('fixture manifest publication failed'); }
    return rename(from, to);
  });
  syncBuiltinESMExports();
  try {
    await assert.rejects(installAdapter('codex-cli', { home: f.home }), /fixture manifest publication failed/);
    assert.ok(injected);
    assert.equal(await fs.readFile(manifest, 'utf8'), before);
    assert.equal(await fs.readFile(join(f.root, 'memos-memory/SKILL.md'), 'utf8'), 'local old edits');
    assert.equal(await fs.readFile(join(f.root, 'memos-cloud-server/SKILL.md'), 'utf8'), 'legacy');
    assert.deepEqual(await fs.readFile(join(f.root, 'memos-cloud-server/cache.pyc')), binary);
  } finally { mock.mock.restore(); syncBuiltinESMExports(); }
});
