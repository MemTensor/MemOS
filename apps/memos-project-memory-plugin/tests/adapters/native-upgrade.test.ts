import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, readdir, rm, writeFile } from 'node:fs/promises';
import { join, dirname } from 'node:path';
import { tmpdir } from 'node:os';
import { createHash } from 'node:crypto';
import { prepareNative } from '../../src/adapters/_shared/native-install.ts';
import { preparePrime } from '../../src/adapters/prime-agent/install.ts';
import { prepareDshConfig } from '../../src/adapters/deepseek-harness/config.ts';
import { getProfile, profiles } from '../../src/adapters/registry.ts';
import { installAdapter, updateInstalledAdapters } from '../../src/adapters/installer.ts';

async function fixture(t: test.TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'pm-native-upgrade-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  return { home, cwd: home };
}
async function manifest(home: string, id: string, value: unknown) {
  const path = join(home, '.memos-project-memory/adapters', `${id}.json`);
  await mkdir(dirname(path), { recursive: true });
  await writeFile(path, JSON.stringify(value));
}
function file(path: string, text = 'old') {
  return { path, hash: createHash('sha256').update(text).digest('hex') };
}

test('native preparation leaves the filesystem untouched and uses the same Skill suite for Doubao', async t => {
  const options = await fixture(t);
  const native = await prepareNative(getProfile('cline-cli'), options);
  assert.equal(native.writes.filter(item => item.path.endsWith('/SKILL.md')).length, 4);
  const doubao = await prepareNative(getProfile('doubao-work'), options);
  assert.deepEqual(doubao.writes.map(item => item.text), native.writes.slice(1).map(item => item.text));
  assert.doesNotMatch(doubao.writes[0]!.text, /\{\{command\}\}/);
  assert.deepEqual(await readdir(options.home), []);
});

test('Doubao upgrades an owned single-Skill manifest in its recorded directory', async t => {
  const options = await fixture(t);
  const root = join(options.home, 'custom-doubao/skills');
  const entry = join(root, 'memos-memory/SKILL.md');
  await mkdir(dirname(entry), { recursive: true });
  await writeFile(entry, 'old');
  await manifest(options.home, 'doubao-work', { installed: true, files: [file(entry)] });
  assert.equal((await updateInstalledAdapters(options))[0]?.status, 'updated');
  assert.deepEqual((await readdir(root)).sort(), ['memos-admin', 'memos-kb', 'memos-memory', 'memos-space']);
  assert.match(await readFile(entry, 'utf8'), /memos add/);
  assert.equal((await updateInstalledAdapters(options))[0]?.status, 'unchanged');
});

test('native upgrade preserves recorded skill and wrapper directories', async t => {
  const options = await fixture(t);
  const root = join(options.home, 'custom/skills'), wrapper = join(options.home, 'custom/extensions/memos-project-memory.js');
  await manifest(options.home, 'cline-cli', { installed: true, files: [file(wrapper), file(join(root, 'memos-project-memory/SKILL.md'))] });
  const plan = await prepareNative(getProfile('cline-cli'), options);
  assert.equal(plan.writes[0]!.path, join(dirname(wrapper), 'memos-project-memory.ts'));
  assert.ok(plan.writes.slice(1).every(item => item.path.startsWith(root + '/')));
  assert.match(plan.writes[0]!.text, /cline-cli\/extension\/index\.ts/);
});

test('Prime upgrade retires its helpers and installs unified commands in the recorded skill directory', async t => {
  const options = await fixture(t), root = join(options.home, 'custom-prime/skills');
  await manifest(options.home, 'prime-agent', { installed: true, files: [file(join(root, 'memos-project-memory/SKILL.md'))] });
  const plan = await preparePrime(options);
  assert.ok(plan.writes.every(item => item.path.startsWith(root + '/')));
  assert.ok(plan.writes.every(item => !item.path.endsWith('.mjs')));
  assert.match(plan.writes.find(item => item.path.endsWith('/memos-space/SKILL.md'))!.text, /memos space create/);
  assert.match(plan.writes.find(item => item.path.endsWith('/memos-memory/SKILL.md'))!.text, /memos search/);
  await assert.rejects(readFile(plan.writes[0]!.path), { code: 'ENOENT' });
});

test('DSH upgrade retains its recorded configuration location despite a new environment default', async t => {
  const options = await fixture(t), dshHome = join(options.home, 'old-dsh');
  const wrapper = join(options.home, 'custom/extensions/memos-project-memory.ts');
  const config = await prepareDshConfig(dshHome, wrapper);
  await mkdir(dshHome, { recursive: true });
  await writeFile(config.write.path, config.write.text);
  await manifest(options.home, 'deepseek-harness', {
    installed: true, files: [file(wrapper), file(join(dshHome, 'skills/memos-project-memory/SKILL.md'))], dshConfig: config.config,
  });
  const plan = await prepareNative(getProfile('deepseek-harness'), { ...options, dshHome: join(options.home, 'new-dsh') });
  assert.equal(plan.configs[0]!.path, config.write.path);
  assert.equal(plan.configs[0]!.before, config.write.text);
  assert.equal(plan.configs[0]!.text, config.write.text);
  assert.equal(await readFile(config.write.path, 'utf8'), config.write.text);
});

test('DSH rejects malformed or edited config before writing native files', async t => {
  const options = await fixture(t), dshHome = join(options.home, '.dsh');
  await mkdir(dshHome, { recursive: true });
  const path = join(dshHome, 'cordis.patch.yml');
  for (const text of ['mapping: value\n', '# memos-project-memory:start\nuser edit\n']) {
    await writeFile(path, text);
    await assert.rejects(prepareNative(getProfile('deepseek-harness'), options), /DSH|configuration/);
    assert.equal(await readFile(path, 'utf8'), text);
    await assert.rejects(readdir(join(options.home, '.memos-project-memory')), { code: 'ENOENT' });
  }
});

test('OpenCode preparation ignores an explicitly uninstalled alternate version and rejects an active one', async t => {
  const options = await fixture(t);
  await manifest(options.home, 'opencode-v2', { installed: false, files: [] });
  await prepareNative(getProfile('opencode-v1'), options);
  await manifest(options.home, 'opencode-v2', { installed: true, files: [] });
  await assert.rejects(prepareNative(getProfile('opencode-v1'), options), /other OpenCode/);
});


test('every adapter remains unchanged on consecutive deployments', async t => {
  for (const profile of profiles) {
    const options = await fixture(t);
    await installAdapter(profile.id, { ...options, ...(profile.id === 'qwenwork-cn' ? { skillDirectory: join(options.home, '.qwenworkcn/identities', 'a'.repeat(64), 'skills') } : {}) });
    for (let attempt = 0; attempt < 2; attempt++) {
      const result = await updateInstalledAdapters(options);
      assert.deepEqual(result.map(({ id, status }) => ({ id, status })), [{ id: profile.id, status: 'unchanged' }]);
    }
  }
});
