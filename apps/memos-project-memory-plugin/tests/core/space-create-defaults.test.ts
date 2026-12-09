import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createServer, type Server } from 'node:http';
import { once } from 'node:events';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { PluginService, configureAgent } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

async function listen(server: Server) {
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  return `http://127.0.0.1:${address.port}`;
}

async function fixture(t: TestContext) {
  const directory = mkdtempSync(join(tmpdir(), 'pm-space-defaults-'));
  const calls: { path: string; body: Record<string, unknown> }[] = [];
  const cloud = createServer(async (req, res) => {
    let raw = ''; for await (const chunk of req) raw += chunk;
    const path = req.url!;
    calls.push({ path, body: JSON.parse(raw || '{}') });
    const creating = path.endsWith('/create/space');
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ code: 0,
      data: creating ? { space_id: 'created-space' } : { topic_detail_list: [] } }));
  });
  const cloudUrl = await listen(cloud);
  const service = new PluginService(directory, { home: directory, codexRoots: [] });
    configureAgent(directory, 'qwen-code');
    // These fixtures exercise explicit commands without automatic Space creation.
    t.mock.method(service['automaticSpace'], 'ensure', async () => {});
  service.configure({ baseUrl: cloudUrl, apiKey: 'fixture-key' });
  const local = createLocalServer(service), localUrl = await listen(local);
  t.after(async () => {
    await new Promise<void>(resolve => local.close(() => resolve()));
    await service.stop();
    await new Promise<void>(resolve => cloud.close(() => resolve()));
    rmSync(directory, { recursive: true, force: true });
  });
  const post = async (path: string, input: unknown) => {
    const response = await fetch(localUrl + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(input) });
    return await response.json() as any;
  };
  return { directory, service, calls, localUrl, post };
}

const projectRoot = '/work/项目 folder';
  for (const [label, args, expected] of [
    ['no options', [], '项目 folder'],
    ['name only', ['--name', '自定义名称'], '自定义名称'],
    ['domain only', ['--domain', '编程'], '项目 folder'],
    ['both options', ['--name', '自定义名称', '--domain', '编程'], '自定义名称'],
  ] as const) test(`engineering create with ${label} uses the project root and sends only space_name`, async t => {
    const f = await fixture(t);
    f.service.store.createProject('Display name differs from folder', projectRoot);
    const { createContext: context } = await f.service.createContext({ agentType: 'qwen-code', nativeSessionId: 'native',
      cwd: projectRoot + '/nested', event: 'turn-start', turnKey: 'first' });
    const cli = fileURLToPath(new URL('../../src/cli/index.ts', import.meta.url));
    const { stdout } = await promisify(execFile)(process.execPath, [cli, 'space', 'create', ...args], {
      cwd: f.directory, env: { PATH: process.env.PATH, MEMOS_PM_URL: f.localUrl, MEMOS_PM_BIND_CONTEXT: context },
    });
    const result = JSON.parse(stdout);
    assert.equal(result.status, 'CREATED', stdout);
    assert.equal(result.data.spaceName, expected);
    assert.equal(result.data.root, projectRoot);
    assert.deepEqual(f.calls[0], { path: '/create/space', body: { space_name: expected } });
    assert.equal(f.service.store.spaceDomains(f.service.config.value.baseUrl, 'created-space'), undefined);
    const state = await fetch(f.localUrl + '/api/state').then(response => response.json()) as any;
    assert.equal(state.projects.find((project: any) => project.id === result.data.projectId).root, projectRoot);
    assert.equal(state.bindings.find((binding: any) => binding.id === result.data.scopeId).root, projectRoot);
    assert.deepEqual((await f.post('/api/create', { context, name: expected })).data, result.data);
    assert.equal(f.calls.filter(call => call.path.includes('create')).length, 1, 'equivalent replay must not create another Space');
  });

test('Viewer create accepts empty name and domain and persists the project path', async t => {
  const f = await fixture(t);
  const result = await f.post('/api/projects', { root: projectRoot, name: 'Friendly project title', agentType: 'qwen-code', spaceName: '', domain: '' });
  assert.equal(result.spaceName, '项目 folder', JSON.stringify(result));
  assert.equal(result.root, projectRoot);
  assert.deepEqual(f.calls[0].body, { space_name: '项目 folder' });
});

test('optional create fields still reject malformed input and require current host identity', async t => {
  const f = await fixture(t);
  const identity = { agentType: 'qwen-code', nativeSessionId: 'native', cwd: projectRoot, event: 'turn-start', turnKey: 'first' };
  const context = await f.service.createContext(identity);
  assert.doesNotMatch(context.createIdentifiers, /创建时由用户明确名称和领域/);
  for (const input of [{ name: 3 }, { domain: [] }, { domain: '字'.repeat(25) }, { root: '/untrusted' }]) {
    assert.equal((await f.post('/api/create', { context: context.createContext, ...input })).status, 'INVALID_INPUT');
  }
  assert.equal((await f.post('/api/create', {})).status, 'CONTEXT_MISSING');
  await f.service.createContext({ ...identity, turnKey: 'second' });
  assert.equal((await f.post('/api/create', { context: context.createContext })).status, 'CONTEXT_MISSING');
  assert.deepEqual(f.calls, []);
});

test('legacy creation receipts with a domain are replayed without another cloud creation', async t => {
  const f = await fixture(t);
  const { createContext: context } = await f.service.createContext({ agentType: 'qwen-code', nativeSessionId: 'native',
    cwd: projectRoot, event: 'turn-start', turnKey: 'first' });
  const created = await f.post('/api/create', { context, name: 'Legacy name', domain: '编程' });
  assert.equal(created.status, 'CREATED');
  f.service.store.db.prepare('UPDATE create_contexts SET request=? WHERE token=?')
    .run(JSON.stringify({ name: 'Legacy name', domain: '编程' }), context);
  assert.deepEqual(await f.post('/api/create', { context, name: 'Legacy name' }), created);
  assert.equal((await f.post('/api/create', { context, name: 'Different name' })).status, 'CONTEXT_MISSING');
  assert.equal(f.calls.filter(call => call.path.includes('create')).length, 1);
});
