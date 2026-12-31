import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import fs, { mkdtemp, mkdir, readFile, readdir, writeFile, rm, symlink, lstat, copyFile } from 'node:fs/promises';
import { join, dirname } from 'node:path';
import { tmpdir } from 'node:os';
import { fileURLToPath } from 'node:url';
import { syncBuiltinESMExports } from 'node:module';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { installAdapter, uninstallAdapter } from '../../src/adapters/installer.ts';

const root = fileURLToPath(new URL('../../', import.meta.url));
const packageVersion = JSON.parse(await readFile(join(root, 'package.json'), 'utf8')).version;
const originalSkill = await readFile(join(root, 'skills/memos-memory/SKILL.md'));

async function fixture(t: TestContext, id = 'codex-cli') {
  const home = await mkdtemp(join(tmpdir(), 'pm-customized-skill-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  const installed = await installAdapter(id, { home });
  const manifestPath = join(home, '.memos-project-memory/adapters', id + '.json');
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  const skill = installed.files.find(path => path.endsWith('/memos-memory/SKILL.md'))!;
  return { home, id, manifestPath, manifest, skill, directory: dirname(skill) };
}
async function oldVersion(f: Awaited<ReturnType<typeof fixture>>) {
  f.manifest.pluginVersion = '1.2.3';
  await writeFile(f.manifestPath, JSON.stringify(f.manifest));
}
async function backups(directory: string) {
  return (await readdir(directory)).filter(name => /^SKILL-.*-customized(?:-\d+)?\.md$/.test(name)).sort();
}

test('hook, extension and native Skill installations record the installed package version', async t => {
  for (const id of ['codex-cli', 'deepseek-harness', 'prime-agent']) {
    const f = await fixture(t, id);
    assert.equal(f.manifest.pluginVersion, packageVersion, id);
  }
});

test('repair archives exact customized content, numbers collisions and retains backups on later repairs', async t => {
  const f = await fixture(t); await oldVersion(f);
  const customized = Buffer.from('自定义指令\n保留原始内容。\n');
  await writeFile(f.skill, customized);
  await writeFile(join(f.directory, 'SKILL-1.2.3-customized.md'), 'first backup');
  await writeFile(join(f.directory, 'SKILL-1.2.3-customized-1.md'), 'second backup');
  const result = await installAdapter(f.id, { home: f.home });
  assert.deepEqual(await readFile(f.skill), originalSkill);
  assert.deepEqual(await readFile(join(f.directory, 'SKILL-1.2.3-customized-2.md')), customized);
  assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized.md'), 'utf8'), 'first backup');
  assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized-1.md'), 'utf8'), 'second backup');
  assert.ok(result.instructions.some(message => message.includes('SKILL-1.2.3-customized-2.md')));
  const manifest = JSON.parse(await readFile(f.manifestPath, 'utf8'));
  assert.equal(manifest.pluginVersion, packageVersion);
  assert.equal(manifest.skillFiles.some((file: { path: string }) => /\/SKILL-[^/]+-customized(?:-\d+)?\.md$/.test(file.path)), false);
  const before = await backups(f.directory);
  await installAdapter(f.id, { home: f.home });
  assert.deepEqual(await backups(f.directory), before);
  await writeFile(f.skill, 'second customization');
  await installAdapter(f.id, { home: f.home });
  assert.equal(await readFile(join(f.directory, `SKILL-${packageVersion}-customized.md`), 'utf8'), 'second customization');
  assert.deepEqual(await readFile(join(f.directory, 'SKILL-1.2.3-customized-2.md')), customized);
});

test('legacy records without a version use unknown rather than the current package version', async t => {
  const f = await fixture(t);
  delete f.manifest.pluginVersion;
  await writeFile(f.manifestPath, JSON.stringify(f.manifest));
  await writeFile(f.skill, 'legacy customization');
  await installAdapter(f.id, { home: f.home });
  assert.equal(await readFile(join(f.directory, 'SKILL-unknown-customized.md'), 'utf8'), 'legacy customization');
  assert.deepEqual(await readFile(f.skill), originalSkill);
});

test('release versions with build metadata retain their exact archive label', async t => {
  const f = await fixture(t);
  f.manifest.pluginVersion = '1.2.3+build.4';
  await writeFile(f.manifestPath, JSON.stringify(f.manifest));
  await writeFile(f.skill, 'versioned customization');
  await installAdapter(f.id, { home: f.home });
  assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3+build.4-customized.md'), 'utf8'), 'versioned customization');
});

test('first installation archives an unrecorded custom Skill and leaves its backup available after uninstall', async t => {
  const home = await mkdtemp(join(tmpdir(), 'pm-unrecorded-skill-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  const directory = join(home, '.agents/skills/memos-memory');
  await mkdir(directory, { recursive: true });
  await writeFile(join(directory, 'SKILL.md'), 'unrecorded custom instructions');
  await installAdapter('codex-cli', { home });
  assert.deepEqual(await readFile(join(directory, 'SKILL.md')), originalSkill);
  assert.equal(await readFile(join(directory, 'SKILL-unknown-customized.md'), 'utf8'), 'unrecorded custom instructions');
  await uninstallAdapter('codex-cli', { home });
  await assert.rejects(lstat(join(directory, 'SKILL.md')), { code: 'ENOENT' });
  assert.equal(await readFile(join(directory, 'SKILL-unknown-customized.md'), 'utf8'), 'unrecorded custom instructions');
});

test('uninstall archives modified entry points, removes their active names and preserves unrelated files', async t => {
  const f = await fixture(t); await oldVersion(f);
  await writeFile(f.skill, 'custom instructions');
  await writeFile(join(f.directory, 'SKILL-1.2.3-customized.md'), 'older backup');
  const reference = join(f.directory, 'references/retrieval.md');
  await writeFile(reference, 'modified reference');
  const binary = Buffer.from([0xff, 0, 0x80]);
  await writeFile(join(f.directory, 'unmanaged.bin'), binary);
  const result = await uninstallAdapter(f.id, { home: f.home });
  await assert.rejects(lstat(f.skill), { code: 'ENOENT' });
  await assert.rejects(lstat(f.manifestPath), { code: 'ENOENT' });
  assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized-1.md'), 'utf8'), 'custom instructions');
  assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized.md'), 'utf8'), 'older backup');
  assert.equal(await readFile(reference, 'utf8'), 'modified reference');
  assert.deepEqual(await readFile(join(f.directory, 'unmanaged.bin')), binary);
  assert.ok(result.instructions.some(message => message.includes('SKILL-1.2.3-customized-1.md')));
  await installAdapter(f.id, { home: f.home });
  assert.deepEqual(await readFile(f.skill), originalSkill);
  assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized-1.md'), 'utf8'), 'custom instructions');
});

test('unmodified Skill removal creates no custom archive', async t => {
  const f = await fixture(t);
  await uninstallAdapter(f.id, { home: f.home });
  await assert.rejects(lstat(f.skill), { code: 'ENOENT' });
  assert.deepEqual(await backups(f.directory), []);
});

test('shared customized entry remains active until the last owner uninstalls', async t => {
  const f = await fixture(t); await oldVersion(f);
  const peer = join(f.home, '.memos-project-memory/adapters/prime-agent.json');
  await writeFile(peer, JSON.stringify({ installed: true, pluginVersion: '1.2.3', files: f.manifest.skillFiles }));
  await writeFile(f.skill, 'shared custom instructions');
  await uninstallAdapter(f.id, { home: f.home });
  assert.equal(await readFile(f.skill, 'utf8'), 'shared custom instructions');
  assert.deepEqual(await backups(f.directory), []);
  await uninstallAdapter('prime-agent', { home: f.home });
  await assert.rejects(lstat(f.skill), { code: 'ENOENT' });
  assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized.md'), 'utf8'), 'shared custom instructions');
});

test('customized Skill symlinks are replaced or removed without changing external targets', async t => {
  const f = await fixture(t); await oldVersion(f);
  const target = join(f.home, 'external.md');
  await writeFile(target, 'external custom instructions');
  await rm(f.skill); await symlink(target, f.skill);
  await installAdapter(f.id, { home: f.home });
  assert.deepEqual(await readFile(f.skill), originalSkill);
  assert.equal((await lstat(f.skill)).isSymbolicLink(), false);
  assert.equal(await readFile(target, 'utf8'), 'external custom instructions');
  assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized.md'), 'utf8'), 'external custom instructions');
  await rm(f.skill); await symlink(target, f.skill);
  await uninstallAdapter(f.id, { home: f.home });
  await assert.rejects(lstat(f.skill), { code: 'ENOENT' });
  assert.equal(await readFile(target, 'utf8'), 'external custom instructions');
});

test('uninstalling a linked Skill directory removes only the host link and keeps external contents', async t => {
  const f = await fixture(t); await oldVersion(f);
  const target = join(f.home, 'external-skill');
  await mkdir(target); await writeFile(join(target, 'SKILL.md'), 'external linked Skill');
  await writeFile(join(target, 'SKILL-older-customized.md'), 'existing external archive');
  await rm(f.directory, { recursive: true }); await symlink(target, f.directory, 'dir');
  await uninstallAdapter(f.id, { home: f.home });
  assert.equal(await readFile(join(target, 'SKILL.md'), 'utf8'), 'external linked Skill');
  await assert.rejects(lstat(f.skill), { code: 'ENOENT' });
  assert.equal((await lstat(f.directory)).isSymbolicLink(), false);
  assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized.md'), 'utf8'), 'external linked Skill');
  assert.equal(await readFile(join(f.directory, 'SKILL-older-customized.md'), 'utf8'), 'existing external archive');
});

test('uninstall never deletes through a linked reference directory', async t => {
  const f = await fixture(t);
  const target = join(f.home, 'external-references'); await mkdir(target);
  const reference = await readFile(join(f.directory, 'references/retrieval.md'));
  await writeFile(join(target, 'retrieval.md'), reference);
  await rm(join(f.directory, 'references'), { recursive: true });
  await symlink(target, join(f.directory, 'references'), 'dir');
  await uninstallAdapter(f.id, { home: f.home });
  await assert.rejects(lstat(f.skill), { code: 'ENOENT' });
  assert.deepEqual(await readFile(join(target, 'retrieval.md')), reference);
  assert.equal((await lstat(join(f.directory, 'references'))).isSymbolicLink(), true);
});

test('failed updates and uninstalls restore customized entries and remove only new archives', async t => {
  for (const operation of ['update', 'uninstall']) await t.test(operation, async t => {
    const f = await fixture(t); await oldVersion(f);
    await writeFile(f.skill, 'custom before failure');
    await writeFile(join(f.directory, 'SKILL-1.2.3-customized.md'), 'existing backup');
    const before = await readFile(f.manifestPath);
    const target = await fs.realpath(f.manifestPath);
    const rename = fs.rename, remove = fs.rm; let injected = false;
    const fail = async () => {
      injected = true;
      assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized-1.md'), 'utf8'), 'custom before failure');
      if (operation === 'update') assert.deepEqual(await readFile(f.skill), originalSkill);
      else await assert.rejects(lstat(f.skill), { code: 'ENOENT' });
      throw new Error('fixture customized Skill transaction failure');
    };
    const mock = operation === 'update'
      ? t.mock.method(fs, 'rename', async (...args: Parameters<typeof fs.rename>) => { if (String(args[1]) === target && !injected) return fail(); return rename(...args); })
      : t.mock.method(fs, 'rm', async (...args: Parameters<typeof fs.rm>) => { if (String(args[0]) === target && !injected) return fail(); return remove(...args); });
    syncBuiltinESMExports();
    try {
      await assert.rejects(operation === 'update' ? installAdapter(f.id, { home: f.home }) : uninstallAdapter(f.id, { home: f.home }), /fixture customized Skill transaction failure/);
      assert.equal(injected, true);
      assert.deepEqual(await readFile(f.manifestPath), before);
      assert.equal(await readFile(f.skill, 'utf8'), 'custom before failure');
      assert.equal(await readFile(join(f.directory, 'SKILL-1.2.3-customized.md'), 'utf8'), 'existing backup');
      await assert.rejects(lstat(join(f.directory, 'SKILL-1.2.3-customized-1.md')), { code: 'ENOENT' });
    } finally { mock.mock.restore(); syncBuiltinESMExports(); }
  });
});

test('build pins package versions in immutable releases and includes version changes in the release hash', async t => {
  const directory = await mkdtemp(join(tmpdir(), 'pm-skill-version-build-'));
  t.after(() => rm(directory, { recursive: true, force: true }));
  await mkdir(join(directory, 'src/cli'), { recursive: true }); await mkdir(join(directory, 'scripts'));
  await copyFile(join(root, 'scripts/build.mjs'), join(directory, 'scripts/build.mjs'));
  await symlink(join(root, 'node_modules'), join(directory, 'node_modules'), 'dir');
  await writeFile(join(directory, 'src/cli/index.ts'), 'export const example = true;\n');
  const metadata = { type: 'module', version: '1.2.3' };
  await writeFile(join(directory, 'package.json'), JSON.stringify(metadata));
  const build = () => promisify(execFile)(process.execPath, ['scripts/build.mjs'], { cwd: directory, timeout: 30000 });
  await build();
  const first = JSON.parse(await readFile(join(directory, 'dist/current.json'), 'utf8')).current;
  const firstPackage = join(directory, 'dist/releases', first, 'package.json');
  assert.equal(JSON.parse(await readFile(firstPackage, 'utf8')).version, '1.2.3');
  await writeFile(join(directory, 'package.json'), JSON.stringify({ ...metadata, version: '2.0.0' }));
  await build();
  const second = JSON.parse(await readFile(join(directory, 'dist/current.json'), 'utf8')).current;
  assert.notEqual(second, first);
  assert.equal(JSON.parse(await readFile(join(directory, 'dist/releases', second, 'package.json'), 'utf8')).version, '2.0.0');
  assert.equal(JSON.parse(await readFile(firstPackage, 'utf8')).version, '1.2.3');
});
