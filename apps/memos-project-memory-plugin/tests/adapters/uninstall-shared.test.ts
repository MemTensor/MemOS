import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, rm, symlink, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { tmpdir } from 'node:os';
import { adapterInstalled, installAdapter, listInstalledAgents, uninstallAdapter } from '../../src/adapters/installer.ts';
import { digest } from '../../src/adapters/_shared/install-files.ts';
import { isNativeInstalled } from '../../src/adapters/_shared/native-install.ts';
import { getProfile } from '../../src/adapters/registry.ts';
import { DoubaoRuntime } from '../../src/adapters/doubao-work/runtime.ts';
import { DoubaoHost } from '../../src/adapters/doubao-work/host.ts';
import type { Store } from '../../src/storage/store.ts';

async function fixture(t: test.TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'pm-uninstall-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  return { home, cwd: home };
}
async function manifest(home: string, id: string, value: unknown) {
  const path = join(home, '.memos-project-memory/adapters', `${id}.json`);
  await mkdir(dirname(path), { recursive: true });
  await writeFile(path, JSON.stringify(value));
  return path;
}

for (const first of ['doubao-work', 'codex-cli']) {
  for (const aliased of [false, true]) {
    test(`${first} uninstall preserves shared Skills through ${aliased ? 'directory aliases' : 'the same directory'} until the final owner leaves`, async t => {
      const options = await fixture(t);
      const directory = join(options.home, 'shared'), alias = join(options.home, 'alias');
      await mkdir(directory);
      if (aliased) await symlink(directory, alias, 'dir');
      const path = join(directory, 'SKILL.md'), otherPath = join(aliased ? alias : directory, 'SKILL.md');
      const privatePath = join(options.home, 'private.md');
      await writeFile(path, 'shared');
      await writeFile(privatePath, 'private');
      const record = { path, hash: digest('shared') };
      const files = [record, { path: privatePath, hash: digest('private') }];
      await manifest(options.home, first, first === 'codex-cli' ? { skillFiles: files } : { installed: true, files });
      await manifest(options.home, 'prime-agent', { installed: true, files: [{ ...record, path: otherPath }] });
      await uninstallAdapter(first, options);
      assert.equal(await readFile(path, 'utf8'), 'shared');
      await assert.rejects(readFile(privatePath), { code: 'ENOENT' });
      assert.equal(await adapterInstalled(getProfile(first), options), false);
      await uninstallAdapter('prime-agent', options);
      await assert.rejects(readFile(path), { code: 'ENOENT' });
    });
  }

  test(`${first} checks other manifests before changing any managed file`, async t => {
    const options = await fixture(t);
    const installed = await installAdapter(first, options);
    const before = await Promise.all(installed.files.map(path => readFile(path, 'utf8')));
    const peer = await manifest(options.home, 'retired-agent', {});
    await writeFile(peer, '{invalid');
    await assert.rejects(uninstallAdapter(first, options), SyntaxError);
    assert.deepEqual(await Promise.all(installed.files.map(path => readFile(path, 'utf8'))), before);
    assert.equal(await adapterInstalled(getProfile(first), options), true);
  });
}

test('a historical unregistered manifest still protects its shared file', async t => {
  const options = await fixture(t), path = join(options.home, 'shared.md');
  await writeFile(path, 'shared');
  const file = { path, hash: digest('shared') };
  await manifest(options.home, 'doubao-work', { installed: true, files: [file] });
  await manifest(options.home, 'retired-agent', { skillFile: path, skillHash: file.hash });
  await uninstallAdapter('doubao-work', options);
  assert.equal(await readFile(path, 'utf8'), 'shared');
});

test('an explicitly uninstalled peer does not keep an owned file alive', async t => {
  const options = await fixture(t), path = join(options.home, 'shared.md');
  await writeFile(path, 'shared');
  const files = [{ path, hash: digest('shared') }];
  await manifest(options.home, 'doubao-work', { installed: true, files });
  await manifest(options.home, 'prime-agent', { installed: false, files });
  await uninstallAdapter('doubao-work', options);
  await assert.rejects(readFile(path), { code: 'ENOENT' });
});

test('uninstalling an absent adapter is a no-op even if another manifest needs repair', async t => {
  const options = await fixture(t);
  const peer = await manifest(options.home, 'retired-agent', {});
  await writeFile(peer, '{invalid');
  assert.deepEqual(await uninstallAdapter('doubao-work', options), { installed: false, files: [], instructions: [] });
  assert.equal(await readFile(peer, 'utf8'), '{invalid');
});

for (const id of ['doubao-work', 'deepseek-harness']) {
  test(`${id} stays discoverable for repair and preserves subsequent user edits on uninstall`, async t => {
    const options = await fixture(t), profile = getProfile(id);
    const installed = await installAdapter(id, options);
    const skill = installed.files.find(path => path.endsWith('/memos-memory/SKILL.md'))!;
    await rm(skill);
    assert.equal(await adapterInstalled(profile, options), true);
    assert.equal(await isNativeInstalled(profile, options), false);
    assert.ok((await listInstalledAgents(options)).some(agent => agent.id === id));
    await installAdapter(id, options);
    assert.equal(await isNativeInstalled(profile, options), true);
    await writeFile(skill, 'user edit');
    assert.equal(await adapterInstalled(profile, options), true);
    assert.equal(await isNativeInstalled(profile, options), false);
    await installAdapter(id, options);
    assert.equal(await readFile(skill, 'utf8'), await readFile(new URL('../../skills/memos-memory/SKILL.md', import.meta.url), 'utf8'));
    assert.equal(await isNativeInstalled(profile, options), true);
    await writeFile(skill, 'new user edit after repair');
    assert.equal(await isNativeInstalled(profile, options), false);
    await uninstallAdapter(id, options);
    assert.equal(await readFile(skill, 'utf8'), 'new user edit after repair');
    assert.equal(await adapterInstalled(profile, options), false);
  });
}

test('DSH remains manageable after its configuration block is removed', async t => {
  const options = await fixture(t), profile = getProfile('deepseek-harness');
  const installed = await installAdapter(profile.id, options);
  const path = installed.files.find(path => path.endsWith('/cordis.patch.yml'))!;
  await writeFile(path, '[]\n');
  assert.equal(await adapterInstalled(profile, options), true);
  assert.equal(await isNativeInstalled(profile, options), false);
  await installAdapter(profile.id, options);
  assert.equal(await isNativeInstalled(profile, options), true);
  await writeFile(path, '[]\n');
  await uninstallAdapter(profile.id, options);
  assert.equal(await adapterInstalled(profile, options), false);
  assert.equal(await readFile(path, 'utf8'), '[]\n');
});

test('a damaged Doubao installation does not open the native host when resolving a turn', async t => {
  const options = await fixture(t);
  const installed = await installAdapter('doubao-work', options);
  await rm(installed.files[0]!);
  const refresh = t.mock.method(DoubaoHost.prototype, 'refresh', async () => {});
  t.mock.method(DoubaoHost.prototype, 'active', () => undefined);
  const runtime = new DoubaoRuntime({} as Store, options.home);
  t.after(() => runtime.close());
  assert.equal(await runtime.bindContext('11', '22'), '');
  assert.equal(refresh.mock.callCount(), 0);
});
