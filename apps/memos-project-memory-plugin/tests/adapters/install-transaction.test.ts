import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { commitInstallPlans, digest, type InstallPlan } from '../../src/adapters/_shared/install-files.ts';

async function fixture(t: test.TestContext) {
  const directory = await fs.mkdtemp(join(tmpdir(), 'pm-install-transaction-'));
  t.after(() => fs.rm(directory, { recursive: true, force: true }));
  return directory;
}
async function plan(directory: string, id: string, shared: string, text = 'new shared skill'): Promise<InstallPlan> {
  const path = join(directory, `${id}.json`), configPath = join(directory, `${id}.config.json`);
  const previous = { installed: true, files: [{ path: shared, hash: digest('old shared skill') }] };
  await fs.writeFile(path, JSON.stringify(previous));
  await fs.writeFile(configPath, 'old configuration');
  return {
    id, path, previous,
    manifest: { installed: true, files: [{ path: shared, hash: digest(text) }] },
    writes: [{ path: shared, text }],
    configs: [{ path: configPath, text: 'new configuration', before: 'old configuration' }],
    instructions: [],
  };
}

test('a failure publishing the second shared manifest restores skills, configs, manifests and obsolete files', async t => {
  const directory = await fixture(t), shared = join(directory, 'shared.md');
  await fs.writeFile(shared, 'old shared skill');
  const first = await plan(directory, 'first', shared), second = await plan(directory, 'second', shared);
  const retired = join(directory, 'retired.md'), added = join(directory, 'added.md');
  await fs.writeFile(retired, 'retired skill helper');
  (first.previous.files as Array<{ path: string; hash: string }>).push({ path: retired, hash: digest('retired skill helper') });
  await fs.writeFile(first.path, JSON.stringify(first.previous));
  first.writes.push({ path: added, text: 'new helper' });
  (first.manifest.files as Array<{ path: string; hash: string }>).push({ path: added, hash: digest('new helper') });
  const paths = [shared, first.path, second.path, first.configs[0]!.path, second.configs[0]!.path, retired];
  const before = await Promise.all(paths.map(path => fs.readFile(path, 'utf8')));
  const rename = fs.rename, failingPath = await fs.realpath(second.path);
  let injected = false;
  const replacement = t.mock.method(fs, 'rename', async (from: Parameters<typeof fs.rename>[0], to: Parameters<typeof fs.rename>[1]) => {
    if (String(to) === failingPath && !injected) {
      injected = true;
      assert.equal(await fs.readFile(shared, 'utf8'), 'new shared skill', 'skill was already replaced before the simulated failure');
      assert.equal(await fs.readFile(first.configs[0]!.path, 'utf8'), 'new configuration');
      assert.equal(await fs.readFile(first.path, 'utf8'), JSON.stringify(first.manifest, null, 2) + '\n', 'first manifest was published before the failure');
      await assert.rejects(fs.readFile(retired), { code: 'ENOENT' });
      throw Object.assign(new Error('simulated manifest rename failure'), { code: 'EIO' });
    }
    return rename(from, to);
  });
  syncBuiltinESMExports();
  try {
    await assert.rejects(commitInstallPlans([first, second]), /simulated manifest rename failure/);
    assert.ok(injected, 'the test reached the actual file commit phase');
    assert.deepEqual(await Promise.all(paths.map(path => fs.readFile(path, 'utf8'))), before);
    await assert.rejects(fs.readFile(added), { code: 'ENOENT' });
    assert.ok(!(await fs.readdir(directory)).some(name => name.startsWith('.memos-install-')), 'staging files are cleaned up');
  } finally {
    replacement.mock.restore();
    syncBuiltinESMExports();
  }
});

test('different desired contents for the same shared path fail before any file is written', async t => {
  const directory = await fixture(t), shared = join(directory, 'shared.md');
  await fs.writeFile(shared, 'old shared skill');
  const first = await plan(directory, 'first', shared, 'first adapter content');
  const second = await plan(directory, 'second', shared, 'second adapter content');
  const paths = [shared, first.path, second.path, first.configs[0]!.path, second.configs[0]!.path];
  const before = await Promise.all(paths.map(path => fs.readFile(path, 'utf8')));
  await assert.rejects(commitInstallPlans([first, second]), /Conflicting adapter contents/);
  assert.deepEqual(await Promise.all(paths.map(path => fs.readFile(path, 'utf8'))), before);
});

test('aliases of one shared file receive the same conflicting-content protection', async t => {
  const directory = await fixture(t), shared = join(directory, 'shared.md'), alias = join(directory, 'alias.md');
  await fs.writeFile(shared, 'old shared skill');
  await fs.symlink(shared, alias);
  const first = await plan(directory, 'first', shared, 'first adapter content');
  const second = await plan(directory, 'second', alias, 'second adapter content');
  await assert.rejects(commitInstallPlans([first, second]), /Conflicting adapter contents/);
  assert.equal(await fs.readFile(shared, 'utf8'), 'old shared skill');
  assert.ok((await fs.lstat(alias)).isSymbolicLink());
});

test('a staging cleanup failure after rename still rolls back the file that was replaced', async t => {
  const directory = await fixture(t), shared = join(directory, 'shared.md');
  await fs.writeFile(shared, 'old shared skill');
  const prepared = await plan(directory, 'first', shared);
  const paths = [shared, prepared.path, prepared.configs[0]!.path];
  const before = await Promise.all(paths.map(path => fs.readFile(path, 'utf8')));
  const rm = fs.rm;
  let injected = false;
  const replacement = t.mock.method(fs, 'rm', async (path: Parameters<typeof fs.rm>[0], options: Parameters<typeof fs.rm>[1]) => {
    if (String(path).includes('/.memos-install-') && !injected) {
      injected = true;
      assert.equal(await fs.readFile(shared, 'utf8'), 'new shared skill', 'rename succeeded before staging cleanup failed');
      throw Object.assign(new Error('simulated staging cleanup failure'), { code: 'EIO' });
    }
    return rm(path, options);
  });
  syncBuiltinESMExports();
  try {
    await assert.rejects(commitInstallPlans([prepared]), /simulated staging cleanup failure/);
    assert.ok(injected);
    assert.deepEqual(await Promise.all(paths.map(path => fs.readFile(path, 'utf8'))), before);
  } finally {
    replacement.mock.restore();
    syncBuiltinESMExports();
  }
});
