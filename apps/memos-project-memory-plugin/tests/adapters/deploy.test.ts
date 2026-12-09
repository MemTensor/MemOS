import test from 'node:test';
import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { lstat, mkdir, mkdtemp, readFile, realpath, rename, rm, stat, symlink, writeFile } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { tmpdir } from 'node:os';
import { installAdapter, updateInstalledAdapters } from '../../src/adapters/installer.ts';

interface InstalledFile { path: string; hash: string }
interface Manifest {
  installed?: boolean;
  skillFile?: string;
  skillHash?: string;
  skillFiles?: InstalledFile[];
  files?: InstalledFile[];
  configPath?: string;
  entries?: Record<string, unknown>;
}

async function fixture(t: test.TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'pm-deploy-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  return { home, cwd: home };
}
const manifestPath = (home: string, id: string) => join(home, '.memos-project-memory/adapters', `${id}.json`);
const hash = (text: string) => createHash('sha256').update(text).digest('hex');
async function readManifest(home: string, id: string): Promise<Manifest> {
  return JSON.parse(await readFile(manifestPath(home, id), 'utf8'));
}
async function saveManifest(home: string, id: string, manifest: Manifest) {
  await writeFile(manifestPath(home, id), JSON.stringify(manifest, null, 2) + '\n');
}
async function makeOld(home: string, id: string, suffix = '/memos-kb/SKILL.md') {
  const manifest = await readManifest(home, id);
  const file = [...(manifest.skillFiles ?? []), ...(manifest.files ?? [])].find(file => file.path.endsWith(suffix))!;
  assert.ok(file, `${id} has ${suffix}`);
  const expected = await readFile(file.path, 'utf8');
  await writeFile(file.path, 'Previously installed MemOS skill.\n');
  file.hash = hash('Previously installed MemOS skill.\n');
  if (manifest.skillFile === file.path) manifest.skillHash = file.hash;
  await saveManifest(home, id, manifest);
  return { manifest, path: file.path, expected };
}

test('deployment updates only recorded active adapters and never installs detected or uninstalled profiles', async t => {
  const options = await fixture(t);
  await installAdapter('claude-code', options);
  await saveManifest(options.home, 'codex-cli', { installed: false });
  const result = await updateInstalledAdapters(options);
  assert.deepEqual(result.map(item => ({ id: item.id, status: item.status })), [{ id: 'claude-code', status: 'unchanged' }]);
  await assert.rejects(stat(join(options.home, '.codex')), { code: 'ENOENT' });
  await assert.rejects(stat(join(options.home, '.cursor')), { code: 'ENOENT' });
  assert.deepEqual(await readManifest(options.home, 'codex-cli'), { installed: false });
});

test('deployment replaces the legacy Skill set in its recorded directory and preserves customized old references', async t => {
  const options = await fixture(t);
  const root = join(options.home, 'custom-skills');
  const files: InstalledFile[] = [];
  for (const skill of ['project-memory', 'create-project-space', 'bind-project-space', 'list-project-spaces', 'unbind-project-space']) {
    const directory = join(root, `memos-${skill}`);
    await mkdir(join(directory, 'references'), { recursive: true });
    for (const name of ['SKILL.md', 'references/cli-contract.md']) {
      const path = join(directory, name);
      const content = `Legacy ${skill} ${name}`;
      await writeFile(path, content);
      files.push({ path, hash: hash(content) });
    }
  }
  const customized = files.at(-1)!.path;
  await writeFile(customized, 'local changes');
  await mkdir(dirname(manifestPath(options.home, 'claude-code')), { recursive: true });
  await saveManifest(options.home, 'claude-code', { skillFile: files[0]!.path, skillHash: files[0]!.hash, skillFiles: files });
  const [result] = await updateInstalledAdapters(options);
  assert.equal(result?.status, 'updated');
  const current = await readManifest(options.home, 'claude-code');
  assert.deepEqual(current.skillFiles!.filter(file => file.path.endsWith('/SKILL.md')).map(file => file.path).sort(),
    ['memos-admin', 'memos-kb', 'memos-memory', 'memos-space'].map(name => join(root, name, 'SKILL.md')));
  for (const file of files.slice(0, -1)) await assert.rejects(readFile(file.path), { code: 'ENOENT' });
  assert.equal(await readFile(customized, 'utf8'), 'local changes');
  assert.ok(!current.skillFiles!.some(file => file.path === customized));
  assert.equal((await updateInstalledAdapters(options))[0]?.status, 'unchanged');
});

test('deployment upgrades owned skills, repairs missing files and removes only unchanged obsolete files', async t => {
  const options = await fixture(t);
  await installAdapter('claude-code', options);
  const old = await makeOld(options.home, 'claude-code');
  const missing = old.manifest.skillFiles!.find(file => file.path.endsWith('/memos-admin/references/installation.md'))!.path;
  const expectedReference = await readFile(missing, 'utf8');
  await rm(missing);
  const obsolete = join(dirname(old.path), 'old-helper.md');
  const customized = join(dirname(old.path), 'old-customized.md');
  await writeFile(obsolete, 'old owned helper');
  await writeFile(customized, 'user changed the retired file');
  old.manifest.skillFiles!.push({ path: obsolete, hash: hash('old owned helper') }, { path: customized, hash: hash('original helper') });
  await saveManifest(options.home, 'claude-code', old.manifest);

  const result = await updateInstalledAdapters(options);
  assert.equal(result[0]?.status, 'updated');
  assert.equal(await readFile(old.path, 'utf8'), old.expected);
  assert.equal(await readFile(missing, 'utf8'), expectedReference);
  await assert.rejects(readFile(obsolete), { code: 'ENOENT' });
  assert.equal(await readFile(customized, 'utf8'), 'user changed the retired file');
  const current = await readManifest(options.home, 'claude-code');
  assert.equal(current.skillFiles!.find(file => file.path === old.path)?.hash, hash(old.expected));
  assert.ok(!current.skillFiles!.some(file => file.path === obsolete));
});

test('deployment retains user-edited current skills and leaves the entire adapter unchanged on conflict', async t => {
  const options = await fixture(t);
  await installAdapter('claude-code', options);
  const old = await makeOld(options.home, 'claude-code');
  const edited = old.manifest.skillFiles!.find(file => file.path.endsWith('/memos-space/SKILL.md'))!.path;
  await writeFile(edited, 'My custom skill text');
  const previousManifest = await readFile(manifestPath(options.home, 'claude-code'), 'utf8');
  const previousConfig = await readFile(old.manifest.configPath!, 'utf8');

  const result = await updateInstalledAdapters(options);
  assert.equal(result[0]?.status, 'failed');
  assert.ok(result[0]?.error?.includes(edited), 'failure identifies the conflicting file');
  assert.equal(await readFile(edited, 'utf8'), 'My custom skill text');
  assert.equal(await readFile(old.path, 'utf8'), 'Previously installed MemOS skill.\n');
  assert.equal(await readFile(manifestPath(options.home, 'claude-code'), 'utf8'), previousManifest);
  assert.equal(await readFile(old.manifest.configPath!, 'utf8'), previousConfig);
});

test('repeated deployment keeps files, install records and hook entries unchanged', async t => {
  const options = await fixture(t);
  await installAdapter('claude-code', options);
  await makeOld(options.home, 'claude-code');
  assert.equal((await updateInstalledAdapters(options))[0]?.status, 'updated');
  const current = await readManifest(options.home, 'claude-code');
  const paths = [manifestPath(options.home, 'claude-code'), current.configPath!, ...current.skillFiles!.map(file => file.path)];
  const before = await Promise.all(paths.map(async path => ({ text: await readFile(path, 'utf8'), mtime: (await stat(path, { bigint: true })).mtimeNs })));
  assert.equal((await updateInstalledAdapters(options))[0]?.status, 'unchanged');
  const after = await Promise.all(paths.map(async path => ({ text: await readFile(path, 'utf8'), mtime: (await stat(path, { bigint: true })).mtimeNs })));
  assert.deepEqual(after, before);
});

test('invalid configuration is reported before skill writes while unrelated adapters still update', async t => {
  const options = await fixture(t);
  await installAdapter('claude-code', options);
  await installAdapter('codex-cli', options);
  const failed = await makeOld(options.home, 'claude-code');
  const good = await makeOld(options.home, 'codex-cli');
  await writeFile(failed.manifest.configPath!, '{ invalid JSON');
  const original = await readFile(manifestPath(options.home, 'claude-code'), 'utf8');

  const result = await updateInstalledAdapters(options);
  assert.equal(result.find(item => item.id === 'claude-code')?.status, 'failed');
  assert.equal(result.find(item => item.id === 'codex-cli')?.status, 'updated');
  assert.equal(await readFile(failed.path, 'utf8'), 'Previously installed MemOS skill.\n');
  assert.equal(await readFile(failed.manifest.configPath!, 'utf8'), '{ invalid JSON');
  assert.equal(await readFile(manifestPath(options.home, 'claude-code'), 'utf8'), original);
  assert.equal(await readFile(good.path, 'utf8'), good.expected);
});

test('shared Codex and dcode skills update both ownership records and remain recognized as installed', async t => {
  const options = await fixture(t);
  await installAdapter('codex-cli', options);
  await installAdapter('deepagents-dcode', options);
  const old = await makeOld(options.home, 'codex-cli');
  const dcode = await readManifest(options.home, 'deepagents-dcode');
  dcode.skillFiles!.find(file => file.path === old.path)!.hash = hash('Previously installed MemOS skill.\n');
  await saveManifest(options.home, 'deepagents-dcode', dcode);

  const result = await updateInstalledAdapters(options);
  assert.equal(result.find(item => item.id === 'codex-cli')?.status, 'updated');
  assert.equal(result.find(item => item.id === 'deepagents-dcode')?.status, 'updated');
  assert.equal(await readFile(old.path, 'utf8'), old.expected);
  for (const id of ['codex-cli', 'deepagents-dcode']) {
    const manifest = await readManifest(options.home, id);
    assert.equal(manifest.skillFiles!.find(file => file.path === old.path)?.hash, hash(old.expected));
    assert.equal(hash(await readFile(old.path, 'utf8')), manifest.skillFiles!.find(file => file.path === old.path)!.hash);
  }
  assert.ok((await updateInstalledAdapters(options)).every(item => item.status === 'unchanged'));
});

test('a failing shared adapter prevents partially updating its shared skills or ownership records', async t => {
  const options = await fixture(t);
  await installAdapter('codex-cli', options);
  await installAdapter('deepagents-dcode', options);
  const old = await makeOld(options.home, 'codex-cli');
  const dcode = await readManifest(options.home, 'deepagents-dcode');
  dcode.skillFiles!.find(file => file.path === old.path)!.hash = hash('Previously installed MemOS skill.\n');
  await saveManifest(options.home, 'deepagents-dcode', dcode);
  await writeFile(dcode.configPath!, '{broken');
  const before = await Promise.all(['codex-cli', 'deepagents-dcode'].map(id => readFile(manifestPath(options.home, id), 'utf8')));

  const result = await updateInstalledAdapters(options);
  assert.ok(result.every(item => item.status === 'failed'));
  assert.equal(await readFile(old.path, 'utf8'), 'Previously installed MemOS skill.\n');
  assert.deepEqual(await Promise.all(['codex-cli', 'deepagents-dcode'].map(id => readFile(manifestPath(options.home, id), 'utf8'))), before);
});

test('deployment follows recorded custom skill and configuration locations', async t => {
  const options = await fixture(t);
  await installAdapter('claude-code', options);
  const manifest = await readManifest(options.home, 'claude-code');
  const originalRoot = join(options.home, '.claude');
  const customRoot = join(options.home, 'custom-agent-home');
  await rename(originalRoot, customRoot);
  manifest.configPath = manifest.configPath!.replace(originalRoot, customRoot);
  manifest.skillFile = manifest.skillFile!.replace(originalRoot, customRoot);
  for (const file of manifest.skillFiles!) file.path = file.path.replace(originalRoot, customRoot);
  await saveManifest(options.home, 'claude-code', manifest);
  const old = await makeOld(options.home, 'claude-code');

  const result = await updateInstalledAdapters(options);
  assert.equal(result[0]?.status, 'updated');
  assert.equal(await readFile(old.path, 'utf8'), old.expected);
  const current = await readManifest(options.home, 'claude-code');
  assert.equal(current.configPath, manifest.configPath);
  assert.ok(current.skillFiles!.every(file => file.path.startsWith(customRoot + '/')));
  await assert.rejects(stat(originalRoot), { code: 'ENOENT' });
});

test('deployment removes retired owned hook events while preserving unrelated hooks and settings', async t => {
  const options = await fixture(t);
  await installAdapter('claude-code', options);
  const manifest = await readManifest(options.home, 'claude-code');
  const config = JSON.parse(await readFile(manifest.configPath!, 'utf8'));
  const retired = { hooks: [{ type: 'command', command: 'old-memos-hook' }] };
  const userHook = { hooks: [{ type: 'command', command: 'my-own-hook' }] };
  manifest.entries!.RetiredMemOSEvent = retired;
  config.hooks.RetiredMemOSEvent = [retired, userHook];
  config.userSetting = 'keep';
  await writeFile(manifest.configPath!, JSON.stringify(config));
  await saveManifest(options.home, 'claude-code', manifest);

  assert.equal((await updateInstalledAdapters(options))[0]?.status, 'updated');
  const current = JSON.parse(await readFile(manifest.configPath!, 'utf8'));
  assert.deepEqual(current.hooks.RetiredMemOSEvent, [userHook]);
  assert.equal(current.userSetting, 'keep');
  assert.ok(!Object.hasOwn((await readManifest(options.home, 'claude-code')).entries!, 'RetiredMemOSEvent'));
});

test('native adapters with missing files remain deployment targets even when installation health checks fail', async t => {
  const options = await fixture(t);
  const installed = await installAdapter('doubao-work', options);
  const skill = installed.files.find(path => path.endsWith('/SKILL.md'))!;
  const expected = await readFile(skill, 'utf8');
  await rm(skill);

  assert.deepEqual((await updateInstalledAdapters(options)).map(item => ({ id: item.id, status: item.status })), [{ id: 'doubao-work', status: 'updated' }]);
  assert.equal(await readFile(skill, 'utf8'), expected);
  assert.equal((await updateInstalledAdapters(options))[0]?.status, 'unchanged');
});


test('deployment groups shared skills through symlink directory aliases and preserves the aliases', async t => {
  const options = await fixture(t);
  await installAdapter('codex-cli', options);
  await installAdapter('deepagents-dcode', options);
  const old = await makeOld(options.home, 'codex-cli');
  const dcode = await readManifest(options.home, 'deepagents-dcode');
  const skills = join(options.home, '.agents/skills'), alias = join(options.home, 'shared-skill-alias');
  await symlink(skills, alias);
  dcode.skillFile = dcode.skillFile!.replace(skills, alias);
  for (const file of dcode.skillFiles!) {
    if (file.path === old.path) file.hash = hash('Previously installed MemOS skill.\n');
    file.path = file.path.replace(skills, alias);
  }
  await saveManifest(options.home, 'deepagents-dcode', dcode);

  const result = await updateInstalledAdapters(options);
  assert.ok(result.every(item => item.status === 'updated'));
  assert.equal(await readFile(old.path, 'utf8'), old.expected);
  assert.equal(await readFile(old.path.replace(skills, alias), 'utf8'), old.expected);
  assert.ok((await lstat(alias)).isSymbolicLink());
  assert.ok((await readManifest(options.home, 'deepagents-dcode')).skillFiles!.every(file => file.path.startsWith(alias + '/')));
  assert.ok((await updateInstalledAdapters(options)).every(item => item.status === 'unchanged'));
});

test('an active installation lock rejects deployment before writing any adapter file', async t => {
  const options = await fixture(t);
  await installAdapter('claude-code', options);
  const old = await makeOld(options.home, 'claude-code');
  const lock = join(options.home, '.memos-project-memory/adapters/install.lock');
  await writeFile(lock, String(process.pid));
  const paths = [old.path, old.manifest.configPath!, manifestPath(options.home, 'claude-code')];
  const before = await Promise.all(paths.map(path => readFile(path, 'utf8')));

  await assert.rejects(updateInstalledAdapters(options), /installation is running/);
  assert.deepEqual(await Promise.all(paths.map(path => readFile(path, 'utf8'))), before);
  assert.equal(await readFile(lock, 'utf8'), String(process.pid), 'another installation still owns the lock');
});


test('deployment CLI reports no installations, successful updates and conflicting file failures with correct exit codes', async t => {
  const options = await fixture(t);
  const entry = fileURLToPath(new URL('../../src/runtime/deploy.ts', import.meta.url));
  const run = () => spawnSync(process.execPath, [entry], {
    cwd: options.cwd,
    env: { ...process.env, HOME: options.home, USERPROFILE: options.home },
    encoding: 'utf8', timeout: 10000,
  });
  const empty = run();
  assert.equal(empty.status, 0, empty.stderr);
  assert.match(empty.stdout, /没有已配置的 Agent/);

  await installAdapter('claude-code', options);
  const old = await makeOld(options.home, 'claude-code');
  const updated = run();
  assert.equal(updated.status, 0, updated.stderr);
  assert.match(updated.stdout, /\[已更新\] claude-code/);
  assert.equal(await readFile(old.path, 'utf8'), old.expected);

  await writeFile(old.path, 'My customized skill');
  const failed = run();
  assert.equal(failed.status, 1, failed.stderr);
  assert.match(failed.stderr, /\[失败\] claude-code/);
  assert.ok(failed.stderr.includes(await realpath(old.path)), 'failure identifies the conflicting file');
  assert.equal(await readFile(old.path, 'utf8'), 'My customized skill');
});

test('deployment rejects non-object JSON configuration and hook containers without changing files', async t => {
  const options = await fixture(t);
  await installAdapter('codex-cli', options);
  const old = await makeOld(options.home, 'codex-cli');
  const before = await readFile(manifestPath(options.home, 'codex-cli'), 'utf8');
  for (const config of [null, [], 'settings', { hooks: [] }, { hooks: null }, { hooks: 'custom' }]) {
    const text = JSON.stringify(config);
    await writeFile(old.manifest.configPath!, text);
    assert.equal((await updateInstalledAdapters(options))[0]?.status, 'failed');
    assert.equal(await readFile(old.manifest.configPath!, 'utf8'), text);
    assert.equal(await readFile(old.path, 'utf8'), 'Previously installed MemOS skill.\n');
    assert.equal(await readFile(manifestPath(options.home, 'codex-cli'), 'utf8'), before);
  }
});

test('retired file symlinks preserve their targets, including broken links, without blocking independent updates', async t => {
  const options = await fixture(t);
  await installAdapter('claude-code', options);
  await installAdapter('codex-cli', options);
  const old = await makeOld(options.home, 'claude-code');
  await makeOld(options.home, 'codex-cli');
  const target = join(options.home, 'user-original.txt');
  await writeFile(target, 'old-owned');
  const links = [join(dirname(old.path), 'retired-link.md'), join(dirname(old.path), 'retired-broken-link.md')];
  await symlink(target, links[0]!);
  await symlink(join(options.home, 'absent-target.txt'), links[1]!);
  old.manifest.skillFiles!.push(...links.map(path => ({ path, hash: hash('old-owned') })));
  await saveManifest(options.home, 'claude-code', old.manifest);
  const results = await updateInstalledAdapters(options);
  assert.ok(results.every(result => result.status === 'updated'), JSON.stringify(results));
  assert.equal(await readFile(target, 'utf8'), 'old-owned');
  for (const link of links) {
    assert.ok((await lstat(link)).isSymbolicLink());
    assert.ok(results.find(result => result.id === 'claude-code')!.instructions?.some(text => text.includes(link)));
  }
  await assert.rejects(readFile(join(options.home, 'absent-target.txt')), { code: 'ENOENT' });
});
