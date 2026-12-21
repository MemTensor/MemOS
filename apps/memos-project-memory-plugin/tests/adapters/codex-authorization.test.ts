import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import childProcess, { type SpawnOptions } from 'node:child_process';
import { EventEmitter } from 'node:events';
import { PassThrough } from 'node:stream';
import { syncBuiltinESMExports } from 'node:module';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { codexAuthorization, readHookInventory } from '../../src/adapters/codex-cli/authorization.ts';
import { installAdapter } from '../../src/adapters/installer.ts';

async function fixture(t: test.TestContext) {
  const home = await mkdtemp(join(tmpdir(), 'pm-hook-trust-'));
  t.after(() => rm(home, { recursive: true, force: true }));
  return home;
}
async function inventory(home: string, trustStatus = 'trusted') {
  const manifest = JSON.parse(await readFile(join(home, '.memos-project-memory/adapters/codex-cli.json'), 'utf8'));
  return { data: [{ cwd: home, hooks: Object.entries(manifest.entries).map(([eventName, value]: [string, any]) => ({
    eventName, command: value.hooks[0].command, sourcePath: manifest.configPath, enabled: true, trustStatus,
  })), errors: [], warnings: [] }] };
}

test('Codex authorization checks every managed definition and does not accept unrelated trusted hooks', async t => {
  const home = await fixture(t);
  await installAdapter('codex-cli', { home });
  let result = await inventory(home);
  t.mock.method(codexAuthorization, 'inventory', async () => result);
  assert.equal((await codexAuthorization.check({ home })).status, 'active');
  for (const trust of ['untrusted', 'modified']) {
    result = await inventory(home, trust);
    const checked = await codexAuthorization.check({ home });
    assert.equal(checked.status, 'pending');
    assert.ok(checked.issues?.some(issue => issue.eventName === 'PreToolUse' && issue.reason === 'untrusted'));
  }
  result = await inventory(home);
  result.data[0]!.hooks[0]!.enabled = false;
  assert.deepEqual((await codexAuthorization.check({ home })).issues, [{eventName: result.data[0]!.hooks[0]!.eventName, reason: 'disabled'}]);
  result = await inventory(home);
  result.data[0]!.hooks[0]!.command = 'unrelated trusted command';
  assert.deepEqual((await codexAuthorization.check({ home })).issues, [{eventName: result.data[0]!.hooks[0]!.eventName, reason: 'missing'}]);
  result = await inventory(home);
  result.data[0]!.hooks[0]!.sourcePath = join(home, 'another/hooks.json');
  assert.equal((await codexAuthorization.check({ home })).status, 'pending');
  result = await inventory(home);
  result.data[0]!.hooks.pop();
  assert.equal((await codexAuthorization.check({ home })).status, 'pending');
  result = { data: [] };
  assert.equal((await codexAuthorization.check({ home })).status, 'unknown');
});

test('native inventory uses only initialize and hooks/list and handles an unavailable host', async t => {
  const home = '/fixture/codex-home', executable = '/fixture/codex', calls: any[] = [];
  let outcome: 'success' | 'missing' | 'unsupported' = 'success';
  // Exercise the stdio protocol without making OS process startup part of its deadline.
  const spawn = t.mock.method(childProcess, 'spawn', ((file: string, args: readonly string[] | undefined, options: SpawnOptions | undefined) => {
    assert.equal(file, executable);
    assert.deepEqual(args, ['app-server', '--stdio']);
    assert.equal(options?.cwd, home);
    assert.equal(options?.env?.CODEX_HOME, home);
    const child = Object.assign(new EventEmitter(), {
      stdin: new PassThrough(), stdout: new PassThrough(), kill: () => true,
    });
    child.stdin.on('data', chunk => queueMicrotask(() => {
      if (outcome === 'missing') return child.emit('error', new Error('ENOENT'));
      const request = JSON.parse(chunk.toString()); calls.push(request);
      if (!request.id) return;
      const response = outcome === 'unsupported' ? { error: { message: 'unsupported' } }
        : { result: request.method === 'initialize' ? {} : { data: [{ cwd: request.params.cwds[0], hooks: [], errors: [] }] } };
      const wire = JSON.stringify({ id: request.id, ...response }) + '\n';
      // Native stdout may split a JSON response across chunks.
      child.stdout.write(wire.slice(0, 8)); child.stdout.write(wire.slice(8));
    }));
    return child;
  }) as unknown as typeof childProcess.spawn);
  syncBuiltinESMExports();
  t.after(() => { spawn.mock.restore(); syncBuiltinESMExports(); });
  const result = await readHookInventory(executable, home, home);
  assert.equal(result.data[0].cwd, home);
  assert.deepEqual(calls.map(row => row.method), ['initialize', 'initialized', 'hooks/list']);
  assert.equal(calls.at(-1).params.forceReload, true);
  outcome = 'missing';
  await assert.rejects(readHookInventory(executable, home, home), /Cannot start/);
  outcome = 'unsupported';
  await assert.rejects(readHookInventory(executable, home, home), /does not support/);
});
