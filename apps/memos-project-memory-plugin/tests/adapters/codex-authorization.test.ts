import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { once } from 'node:events';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { codexAuthorization, readHookInventory } from '../../src/adapters/codex-cli/authorization.ts';
import { installAdapter } from '../../src/adapters/installer.ts';
import { PluginService } from '../../src/server/service.ts';
import { createLocalServer } from '../../src/server/http.ts';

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
    assert.equal((await codexAuthorization.check({ home })).status, 'pending');
  }
  result = await inventory(home);
  result.data[0]!.hooks[0]!.enabled = false;
  assert.equal((await codexAuthorization.check({ home })).status, 'pending');
  result = await inventory(home);
  result.data[0]!.hooks[0]!.command = 'unrelated trusted command';
  assert.equal((await codexAuthorization.check({ home })).status, 'pending');
  result = await inventory(home);
  result.data[0]!.hooks[0]!.sourcePath = join(home, 'another/hooks.json');
  assert.equal((await codexAuthorization.check({ home })).status, 'pending');
  result = await inventory(home);
  result.data[0]!.hooks.pop();
  assert.equal((await codexAuthorization.check({ home })).status, 'pending');
  result = { data: [] };
  assert.equal((await codexAuthorization.check({ home })).status, 'unknown');
});

test('Viewer install, repair and recheck report pending authorization until native trust is confirmed', async t => {
  const home = await fixture(t);
  let trust = 'untrusted', fail = false;
  t.mock.method(codexAuthorization, 'inventory', async () => {
    if (fail) throw new Error('host unavailable');
    return inventory(home, trust);
  });
  const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
  const server = createLocalServer(service);
  t.after(async () => { await new Promise<void>(resolve => server.close(() => resolve())); service.close(); });
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  const port = address.port;
  async function request(operation: string, method = 'POST') {
    const response = await fetch(`http://127.0.0.1:${port}/api/adapters/codex-cli/${operation}`, {
      method, ...(method === 'POST' ? { headers: { 'Content-Type': 'application/json' }, body: '{}' } : {}),
    });
    assert.equal(response.status, 200);
    return response.json() as Promise<any>;
  }
  assert.equal((await request('install')).authorization.status, 'pending');
  trust = 'trusted';
  assert.equal((await request('authorization', 'GET')).status, 'active');
  trust = 'modified';
  assert.equal((await request('repair')).authorization.status, 'pending');
  const hookFile = join(home, '.codex/hooks.json'), before = await readFile(hookFile, 'utf8');
  fail = true;
  const failed = await request('repair');
  assert.equal(failed.installed, true);
  assert.equal(failed.authorization.status, 'unknown');
  assert.equal(await readFile(hookFile, 'utf8'), before);
  assert.equal(JSON.stringify(failed).includes('trusted_hash'), false);
  assert.equal((await request('uninstall')).authorization, undefined);
});

test('native inventory uses only initialize and hooks/list and handles an unavailable host', async t => {
  const home = await fixture(t), executable = join(home, 'codex'), requests = join(home, 'requests.jsonl');
  await writeFile(executable, `#!${process.execPath}
const fs = require('node:fs');
require('node:readline').createInterface({input:process.stdin}).on('line', line => {
 const r=JSON.parse(line); fs.appendFileSync(${JSON.stringify(requests)},line+'\\n');
 if(r.id)process.stdout.write(JSON.stringify({id:r.id,result:r.method==='initialize'?{codexHome:process.env.CODEX_HOME}:{data:[{cwd:r.params.cwds[0],hooks:[],errors:[]}]}})+'\\n');
});
`, { mode: 0o755 });
  const result = await readHookInventory(executable, home, home);
  assert.equal(result.data[0].cwd, home);
  const calls = (await readFile(requests, 'utf8')).trim().split('\n').map(line => JSON.parse(line));
  assert.deepEqual(calls.map(row => row.method), ['initialize', 'initialized', 'hooks/list']);
  assert.equal(calls.at(-1).params.forceReload, true);
  await assert.rejects(readHookInventory(join(home, 'missing'), home, home));
  await writeFile(executable, `#!${process.execPath}\nprocess.stdout.write('{"id":1,"error":{"message":"unsupported"}}\\n');\n`, { mode: 0o755 });
  await assert.rejects(readHookInventory(executable, home, home), /不支持/);
});
