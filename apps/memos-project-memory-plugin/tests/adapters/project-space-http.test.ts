import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { run, type Request } from '../../src/cli/run.ts';
import { PluginService, configureAgent } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
const execute = promisify(execFile);

for (const agentType of ['qwen-code', 'qwenwork-cn']) test(`${agentType}: dialog CLI and trusted host identity manage one project across CLI bind/unbind, local binding API and expiry`, async t => {
  const directory = await mkdtemp(join(tmpdir(), 'pm-project-http-'));
  const service = new PluginService(directory, { home: directory, codexRoots: [] });
  const calls: string[] = [];
  service.cloud.call = async endpoint => { calls.push(endpoint); throw new Error('unexpected cloud call'); };
  const server = createLocalServer(service); server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  t.after(async () => {
    await new Promise<void>(resolve => server.close(() => resolve())); service.close();
    await rm(directory, { recursive: true, force: true });
  });
  configureAgent(directory, agentType);
  t.mock.method(service['automaticSpace'], 'ensure', async () => {});
  const identity = { agentType, nativeSessionId: 'dialog', cwd: '/current-project', event: 'turn-start', turnKey: 'one' };
  const context = await service.createContext(identity);
  assert.ok(context.createIdentifiers.includes(`MEMOS_PM_BIND_CONTEXT='${context.createContext}'`));
  assert.doesNotMatch(context.createIdentifiers, /\.mjs|memos-pm/);
  const env = { ...process.env, MEMOS_PM_URL: `http://127.0.0.1:${address.port}`,
    CODEX_THREAD_ID: '', DSH_SESSION_ID: '', COPILOT_AGENT_SESSION_ID: '', RLM_SESSION_ID: '',
    MEMOS_PM_BIND_CONTEXT: '', MEMOS_PM_BIND_SESSION: '' };
  const native = { ...env, MEMOS_PM_BIND_SESSION: JSON.stringify({ agentType: identity.agentType, nativeSessionId: identity.nativeSessionId }) };
  const current = { ...env, MEMOS_PM_BIND_CONTEXT: context.createContext };
  const invoke = async (args: string[], environment = current) => JSON.parse((await execute(process.execPath,
    ['src/cli/index.ts', 'space', ...args], { env: environment })).stdout);
  const localApi = async (path: string, body: unknown) => {
    const response = await fetch(`http://127.0.0.1:${address.port}${path}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    assert.equal(response.status, 200);
    return await response.json();
  };
  const projectBindings = async (environment = current) => {
    const context = environment.MEMOS_PM_BIND_CONTEXT || (await localApi('/api/bind-context',
      JSON.parse(environment.MEMOS_PM_BIND_SESSION))).context;
    return localApi('/api/project-spaces', { context });
  };
  assert.equal((await projectBindings()).status, 'EMPTY');
  assert.deepEqual(calls, []);
  const bound = await invoke(['bind', '--space-id', 'target']);
  assert.equal(bound.status, 'BOUND'); assert.equal(bound.data.root, identity.cwd);
  assert.equal(service.state().sessions.length, 0);
  assert.equal((await invoke(['bind', '--space-id', 'target'], native)).status, 'ALREADY_BOUND');
  assert.equal(calls.length,0);
  service.store.bind(bound.data.scopeId, 'remaining', service.config.value.baseUrl, '');
  service.store.bind(bound.data.scopeId, 'selected', service.config.value.baseUrl, 'Selected');
  const other = service.store.bindProject('Other', '/other-project', 'target', service.config.value.baseUrl, identity.agentType, 'Other');
  const before = service.store.row('SELECT total_changes() AS count')!.count;
  const listed = await projectBindings(native);
  assert.equal(listed.status, 'FOUND');
  assert.deepEqual(listed.data, { agentType: identity.agentType, root: identity.cwd, spaces: [{ spaceId: 'target', name: '' }, { spaceId: 'remaining', name: '' }, { spaceId: 'selected', name: 'Selected' }] });
  assert.equal(service.store.row('SELECT total_changes() AS count')!.count, before);
  await service.createContext({ ...identity, event: 'turn-end' });
  const next = await service.createContext({ ...identity, turnKey: 'two' });
  const nextContext = { ...env, MEMOS_PM_BIND_CONTEXT: next.createContext };
  assert.notEqual(next.createContext, context.createContext);
  assert.equal((await projectBindings(current)).status, 'CONTEXT_MISSING');
  assert.deepEqual((await projectBindings(nextContext)).data, listed.data);
  await assert.rejects(invoke(['unbind', '--space-id', 'target'], current), error => {
    assert.equal(JSON.parse((error as Error & { stdout: string }).stdout).status, 'CONTEXT_MISSING'); return true;
  });
  assert.deepEqual(service.store.spaces(bound.data.scopeId), listed.data.spaces);
  const removed = await invoke(['unbind', '--space-id', 'target'], nextContext);
  assert.equal(removed.status, 'UNBOUND');
  assert.deepEqual(removed.data.spaces, [{ spaceId: 'remaining', name: '' }, { spaceId: 'selected', name: 'Selected' }]);
  assert.deepEqual(service.store.binding(other.scopeId)?.spaceIds, ['target']);
  assert.equal((await invoke(['unbind', '--space-id', 'target'], nextContext)).status, 'NOT_BOUND');
  assert.equal((await invoke(['unbind', '--space-id', 'selected'], nextContext)).status, 'UNBOUND');
  assert.deepEqual((await projectBindings(nextContext)).data.spaces, [{ spaceId: 'remaining', name: '' }]);
  await service.createContext({ ...identity, turnKey: 'two', event: 'turn-end' });
  await assert.rejects(invoke(['unbind', '--space-id', 'remaining'], nextContext), error => {
    assert.equal(JSON.parse((error as Error & { stdout: string }).stdout).status, 'CONTEXT_MISSING'); return true;
  });
  assert.deepEqual(service.store.spaces(bound.data.scopeId), [{ spaceId: 'remaining', name: '' }]);
  await service.createContext({ ...identity, turnKey: 'three' });
  assert.equal((await invoke(['unbind', '--space-id', 'remaining'], native)).status, 'UNBOUND');
  assert.equal((await projectBindings(native)).status, 'EMPTY');
  assert.equal(await service.activation(identity), false);
  assert.deepEqual(calls, []);
  assert.equal(service.store.rows('SELECT id FROM traces').length, 0);
  await service.createContext({ ...identity, turnKey: 'three', event: 'turn-end' });
  assert.equal((await projectBindings(nextContext)).status, 'CONTEXT_MISSING');
  for (const args of [['bind', '--space-id', 'target'], ['unbind', '--space-id', 'target']])
    await assert.rejects(invoke(args, nextContext), error => {
      assert.equal(JSON.parse((error as Error & { stdout: string }).stdout).status, 'CONTEXT_MISSING'); return true;
    });
});


test('native session search resolves the active turn and refuses its expired context', async t => {
  const home = await mkdtemp(join(tmpdir(), 'pm-native-search-'));
  const service = new PluginService(home, {home, codexRoots: []});
  const server = createLocalServer(service);
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const address = server.address();
  assert.ok(address && typeof address !== 'string');
  t.after(async () => {
    await new Promise<void>(resolve => server.close(() => resolve()));
    service.close();
    await rm(home, {recursive: true, force: true});
  });
  service.configure({authMode: 'none'});
  const source = {agentType: 'copilot-cli', nativeSessionId: 'active', nativeTurnId: 'native-turn', cwd: home, event: 'turn-start' as const};
  service.store.bindProject('Fixture', home, 'bound', service.config.value.baseUrl, source.agentType);
  const token = (await service.createContext(source)).createContext;
  await service.event(source);
  let searches = 0;
  service.cloud.call = async <T>(endpoint: string, body: unknown) => {
    assert.equal(endpoint, 'search/memory');
    assert.deepEqual(body, { user_id: 'memos-cli', query: 'prior decision', space_ids: ['bound'], include_memory_view: ['detail_factual', 'preference', 'tool_memory', 'skill', 'profile', 'event', 'project'] });
    searches++;
    return {content: '- decision'} as T;
  };
  const calls: Array<{path: string; body: unknown}> = [];
  const request: Request = async <T>(path: string, body: unknown) => {
    calls.push({path, body});
    const res = await fetch(`http://127.0.0.1:${address.port}${path}`, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body),
    });
    return await res.json() as T;
  };
  const args = ['search', 'prior decision'];
  assert.equal((await run(args, request, {COPILOT_AGENT_SESSION_ID: source.nativeSessionId})).status, 'FOUND');
  assert.deepEqual(calls, [
    {path: '/api/bind-context', body: {agentType: source.agentType, nativeSessionId: source.nativeSessionId}},
    {path: '/api/search', body: {context: token, query: 'prior decision'}},
  ]);
  await service.createContext({...source, event: 'turn-end'});
  assert.equal((await run(args, request, {MEMOS_PM_BIND_CONTEXT: token})).status, 'CONTEXT_MISSING');
  assert.equal(searches, 1);
});
