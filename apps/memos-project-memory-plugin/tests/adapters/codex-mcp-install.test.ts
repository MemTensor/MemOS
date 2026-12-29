import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, readFile, rm, writeFile } from 'node:fs/promises';
import fs from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { join } from 'node:path';
import { installAdapter, uninstallAdapter, deployAdapters } from '../../src/adapters/installer.ts';
const originalPath = process.env.PATH;

async function fixture(t: test.TestContext) {
  const home = await mkdtemp('/tmp/memos-codex-install-');
  const bin = join(home, 'bin');
  await mkdir(bin);
  await writeFile(join(bin, 'codex'), '#!/bin/sh\nprintf "codex-cli 0.149.0\\n"\n', { mode: 0o755 });
  process.env.PATH = bin;
  t.after(async () => { process.env.PATH = originalPath; await rm(home, { recursive: true, force: true }); });
  await mkdir(join(home, '.codex'));
  return { home, cwd: home };
}

test('Codex labels every hook and upgrades an unlabeled installation without touching other tools', async t => {
  const options = await fixture(t);
  const path = join(options.home, '.codex/hooks.json');
  const manifestPath = join(options.home, '.memos-project-memory/adapters/codex-cli.json');
  const other = { hooks: [{ type: 'command', command: 'other', statusMessage: 'Another tool' }] };
  await writeFile(path, JSON.stringify({ hooks: { PostToolUse: [other] } }));
  await installAdapter('codex-cli', options);
  const labels: Record<string, string> = {
    SessionStart: 'Loading project context',
    UserPromptSubmit: 'Recalling relevant memories',
    PreToolUse: 'Linking commands to the current turn',
    PostToolUse: 'Recording tool calls and results',
    PreCompact: 'Saving context before compaction',
    PostCompact: 'Updating context after compaction',
    SubagentStop: 'Recording subagent activity',
    Interrupt: 'Saving interrupted conversation',
    Stop: 'Recording assistant response',
    SessionEnd: 'Finalizing session history',
  };
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  const config = JSON.parse(await readFile(path, 'utf8'));
  assert.deepEqual(Object.keys(manifest.entries).sort(), Object.keys(labels).sort());
  for (const [event, label] of Object.entries(labels)) {
    const hook = manifest.entries[event].hooks[0];
    assert.equal(hook.statusMessage, 'MemOS CLI · ' + label);
    assert.deepEqual(config.hooks[event].at(-1), manifest.entries[event]);
    delete hook.statusMessage;
    delete config.hooks[event].at(-1).hooks[0].statusMessage;
  }
  await writeFile(path, JSON.stringify(config));
  await writeFile(manifestPath, JSON.stringify(manifest));
  await installAdapter('codex-cli', options);
  await installAdapter('codex-cli', options);
  const updated = JSON.parse(await readFile(path, 'utf8')).hooks;
  for (const [event, label] of Object.entries(labels)) {
    const original = manifest.entries[event];
    original.hooks[0].statusMessage = 'MemOS CLI · ' + label;
    assert.deepEqual(updated[event], event === 'PostToolUse' ? [other, original] : [original]);
  }
  await uninstallAdapter('codex-cli', options);
  assert.deepEqual(JSON.parse(await readFile(path, 'utf8')).hooks, { PostToolUse: [other] });
});

test('Codex owns one stdio MCP config block alongside hooks and preserves unrelated TOML on update/uninstall', async t => {
  const options = await fixture(t), path = join(options.home, '.codex/config.toml');
  const original = '# my comment\nmodel = "host-model"\n[mcp_servers.other]\ncommand = "other-server"\n';
  await writeFile(path, original);
  const installed = await installAdapter('codex-cli', options);
  assert.ok(installed.files.includes(path));
  const first = await readFile(path, 'utf8');
  assert.ok(first.startsWith(original));
  assert.match(first, /\[mcp_servers\.memos\]/);
  assert.match(first, /mcp\/server\.ts/);
  assert.equal((await deployAdapters(options)).find(item => item.id === 'codex-cli')?.status, 'unchanged');
  assert.equal(await readFile(path, 'utf8'), first);
  await uninstallAdapter('codex-cli', options);
  assert.equal(await readFile(path, 'utf8'), original);
});

test('Codex rejects unowned or edited MCP registration before changing hooks or Skills', async t => {
  for (const existing of ['[mcp_servers.memos]\ncommand = "user-server"\n', '["mcp_servers"."memos"]\ncommand = "user-server"\n', 'mcp_servers = { other = { command = "other" } }\n']) {
    const options = await fixture(t), path = join(options.home, '.codex/config.toml');
    await writeFile(path, existing);
    await assert.rejects(installAdapter('codex-cli', options), /MCP/);
    assert.equal(await readFile(path, 'utf8'), existing);
    await assert.rejects(readFile(join(options.home, '.codex/hooks.json')), { code: 'ENOENT' });
  }
  const options = await fixture(t), path = join(options.home, '.codex/config.toml');
  await installAdapter('codex-cli', options);
  const edited = (await readFile(path, 'utf8')).replace(/command = .*\n/, 'command = "my-command"\n');
  await writeFile(path, edited);
  assert.equal((await deployAdapters(options)).find(item => item.id === 'codex-cli')?.status, 'failed');
  await assert.rejects(uninstallAdapter('codex-cli', options), /MCP/);
  assert.equal(await readFile(path, 'utf8'), edited);
  assert.ok(await readFile(join(options.home, '.codex/hooks.json')));
});

test('Codex uninstall validates hooks before changing MCP, Skills or its ownership record', async t => {
  const options = await fixture(t);
  await installAdapter('codex-cli', options);
  const manifestPath = join(options.home, '.memos-project-memory/adapters/codex-cli.json');
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  const paths = [manifest.codexConfig.path, manifest.configPath, manifestPath, ...manifest.skillFiles.map((file: { path: string }) => file.path)];
  await writeFile(manifest.configPath, '{broken json');
  const before = await Promise.all(paths.map(path => readFile(path, 'utf8')));
  await assert.rejects(uninstallAdapter('codex-cli', options), SyntaxError);
  assert.deepEqual(await Promise.all(paths.map(path => readFile(path, 'utf8'))), before);
});

test('Codex uninstall rolls configuration and Skill removals back if deleting its final manifest fails', async t => {
  const options = await fixture(t);
  await installAdapter('codex-cli', options);
  const manifestPath = join(options.home, '.memos-project-memory/adapters/codex-cli.json');
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  const paths = [manifest.codexConfig.path, manifest.configPath, manifestPath, ...manifest.skillFiles.map((file: { path: string }) => file.path)];
  const before = await Promise.all(paths.map(path => readFile(path, 'utf8')));
  const remove = fs.rm;
  const manifestTarget = await fs.realpath(manifestPath);
  let injected = false;
  const mock = t.mock.method(fs, 'rm', async (...args: Parameters<typeof fs.rm>) => {
    if ([manifestPath, manifestTarget].includes(String(args[0])) && !injected) {
      injected = true;
      assert.doesNotMatch(await readFile(manifest.codexConfig.path, 'utf8'), /\[mcp_servers\.memos\]/);
      await assert.rejects(readFile(manifest.skillFiles[0].path), { code: 'ENOENT' });
      throw Object.assign(new Error('fixture final manifest removal failed'), { code: 'EIO' });
    }
    return remove(...args);
  });
  syncBuiltinESMExports();
  try {
    await assert.rejects(uninstallAdapter('codex-cli', options), /fixture final manifest removal failed/);
    assert.equal(injected, true);
    assert.deepEqual(await Promise.all(paths.map(path => readFile(path, 'utf8'))), before);
  } finally { mock.mock.restore(); syncBuiltinESMExports(); }
});

test('Codex uninstall restores its MCP block when the hook configuration replacement fails', async t => {
  const options = await fixture(t);
  await installAdapter('codex-cli', options);
  const manifestPath = join(options.home, '.memos-project-memory/adapters/codex-cli.json');
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  const paths = [manifest.codexConfig.path, manifest.configPath, manifestPath, ...manifest.skillFiles.map((file: { path: string }) => file.path)];
  const before = await Promise.all(paths.map(path => readFile(path, 'utf8')));
  const rename = fs.rename, target = await fs.realpath(manifest.configPath);
  let injected = false;
  const mock = t.mock.method(fs, 'rename', async (...args: Parameters<typeof fs.rename>) => {
    if (String(args[1]) === target && !injected) {
      injected = true;
      assert.doesNotMatch(await readFile(manifest.codexConfig.path, 'utf8'), /\[mcp_servers\.memos\]/);
      throw Object.assign(new Error('fixture hook replacement failed'), { code: 'EIO' });
    }
    return rename(...args);
  });
  syncBuiltinESMExports();
  try {
    await assert.rejects(uninstallAdapter('codex-cli', options), /fixture hook replacement failed/);
    assert.equal(injected, true);
    assert.deepEqual(await Promise.all(paths.map(path => readFile(path, 'utf8'))), before);
  } finally { mock.mock.restore(); syncBuiltinESMExports(); }
});

test('Codex transactional uninstall preserves Skill files referenced by another Agent', async t => {
  const options = await fixture(t);
  await installAdapter('codex-cli', options);
  const manifestPath = join(options.home, '.memos-project-memory/adapters/codex-cli.json');
  const manifest = JSON.parse(await readFile(manifestPath, 'utf8'));
  const otherPath = join(options.home, '.memos-project-memory/adapters/claude-code.json');
  const other = JSON.stringify({ installed: true, skillFiles: manifest.skillFiles });
  await writeFile(otherPath, other);
  const before = await Promise.all(manifest.skillFiles.map((file: { path: string }) => readFile(file.path, 'utf8')));
  await uninstallAdapter('codex-cli', options);
  assert.deepEqual(await Promise.all(manifest.skillFiles.map((file: { path: string }) => readFile(file.path, 'utf8'))), before);
  assert.equal(await readFile(otherPath, 'utf8'), other);
  await assert.rejects(readFile(manifestPath), { code: 'ENOENT' });
});

test('explicit CLI-only repair preserves foreign MCP while default deployment reports the conflict', async t => {
  const options = await fixture(t);
  const config = join(options.home, '.codex/config.toml');
  const original = '[mcp_servers.memos]\ncommand = "existing-user-server"\n';
  await writeFile(config, original);
  await installAdapter('codex-cli', {...options, codexShellOnly:true});
  const hooks = JSON.parse(await readFile(join(options.home, '.codex/hooks.json'), 'utf8'));
  assert.ok(hooks.hooks.PreToolUse.some((entry: {matcher: string}) => entry.matcher === 'Bash'));
  await installAdapter('codex-cli', options);
  assert.equal((await deployAdapters(options)).find(item => item.id === 'codex-cli')?.status, 'failed');
  await uninstallAdapter('codex-cli', options);
  assert.equal(await readFile(config, 'utf8'), original);
});

test('default deployment upgrades a Codex CLI-only record to include MCP', async t => {
  const options = await fixture(t);
  await installAdapter('codex-cli', { ...options, codexShellOnly: true });
  const results = await deployAdapters(options);
  assert.equal(results.find(item => item.id === 'codex-cli')?.status, 'updated');
  const manifest = JSON.parse(await readFile(join(options.home, '.memos-project-memory/adapters/codex-cli.json'), 'utf8'));
  assert.equal(manifest.codexShellOnly, undefined);
  assert.equal(manifest.mcp.status, 'configured');
  assert.match(await readFile(join(options.home, '.codex/config.toml'), 'utf8'), /\[mcp_servers\.memos\]/);
});
