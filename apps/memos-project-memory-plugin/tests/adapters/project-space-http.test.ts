import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { execFile } from 'node:child_process';
import { promisify } from 'node:util';
import { mkdtemp, readFile, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../../src/server/service.ts';
import { createLocalServer } from '../../src/server/http.ts';
const execute = promisify(execFile);

for (const agentType of ['qwen-code', 'qwenwork-cn']) test(`${agentType}: dialog CLI and current launcher manage one project across bind, local list, unbind and expiry`, async t => {
  const directory = await mkdtemp(join(tmpdir(), 'pm-project-http-'));
  const service = new PluginService(directory, { home: directory, codexRoots: [] });
  const calls: string[] = [];
  service.cloud.call = async <T>(endpoint: string, input: unknown) => {
    calls.push(endpoint);
    if (endpoint === 'get/memory') return { topic_detail_list: [] } as T;
    assert.equal(endpoint, 'get/space');
    assert.deepEqual(input, { space_id: 'target' });
    return { space_id: 'target', space_name: 'Existing' } as T;
  };
  service.store.setSpaceDomains(service.config.value.baseUrl, 'target', ['编程']);
  const server = createLocalServer(service); server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  t.after(async () => {
    await new Promise<void>(resolve => server.close(() => resolve())); service.close();
    await rm(directory, { recursive: true, force: true });
  });
  const identity = { agentType, nativeSessionId: 'dialog', cwd: '/current-project', event: 'turn-start', turnKey: 'one' };
  const context = await service.createContext(identity);
  assert.match(context.createIdentifiers, /unbind --space-id '<按解绑规则确定的 Space ID>'/);
  assert.match(context.createIdentifiers, /--space-id '<用户提供的 Space ID>'/);
  const launcher = join(directory, 'bind', context.createContext + '.mjs');
  const script = await readFile(launcher, 'utf8');
  const legacy = script.replace("['spaces', 'unbind'].includes(args[0]) ? args : ['bind', ...args]", "['bind', ...args]");
  assert.notEqual(legacy, script);
  await writeFile(launcher, legacy);
  assert.equal((await service.createContext({ ...identity, event: 'trace-available' })).createContext, context.createContext);
  assert.equal(await readFile(launcher, 'utf8'), script);
  const env = { ...process.env, MEMOS_PM_URL: `http://127.0.0.1:${address.port}` };
  const sessionEnv = { ...env, CODEX_THREAD_ID: '', DSH_SESSION_ID: '', COPILOT_AGENT_SESSION_ID: '', RLM_SESSION_ID: '', MEMOS_PM_BIND_CONTEXT: '',
    MEMOS_PM_BIND_SESSION: JSON.stringify({ agentType: identity.agentType, nativeSessionId: identity.nativeSessionId }) };
  const invoke = async (args: string[], native = false, entry = launcher) => JSON.parse((await execute(process.execPath,
    native ? ['src/cli/index.ts', ...args] : [entry, ...args], { env: native ? sessionEnv : env, cwd: native ? undefined : tmpdir() })).stdout);
  assert.equal((await invoke(['spaces'])).status, 'EMPTY');
  assert.deepEqual(calls, []);
  service.configure({ apiKey: 'fixture-key' });
  const bound = await invoke(['--space-id', 'target']);
  assert.equal(bound.status, 'BOUND'); assert.equal(bound.data.root, identity.cwd);
  assert.equal(service.state().sessions.length, 0);
  assert.deepEqual(calls, ['get/space', 'get/memory']);
  assert.equal((await invoke(['bind', '--space-id', 'target'], true)).status, 'ALREADY_BOUND');
  service.store.bind(bound.data.scopeId, 'remaining', service.config.value.baseUrl, '');
  service.store.bind(bound.data.scopeId, 'selected', service.config.value.baseUrl, 'Selected');
  const other = service.store.bindProject('Other', '/other-project', 'target', service.config.value.baseUrl, identity.agentType, 'Other');
  service.configure({ apiKey: '' });
  const callsBeforeLocal = calls.length;
  const before = service.store.row('SELECT total_changes() AS count')!.count;
  const listed = await invoke(['spaces'], true);
  assert.equal(listed.status, 'FOUND');
  assert.deepEqual(listed.data, { agentType: identity.agentType, root: identity.cwd, spaces: [{ spaceId: 'target', name: 'Existing' }, { spaceId: 'remaining', name: '' }, { spaceId: 'selected', name: 'Selected' }] });
  assert.equal(service.store.row('SELECT total_changes() AS count')!.count, before);
  const stale = join(directory, 'stale.mjs'); await writeFile(stale, script);
  await service.createContext({ ...identity, event: 'turn-end' });
  const next = await service.createContext({ ...identity, turnKey: 'two' });
  const nextLauncher = join(directory, 'bind', next.createContext + '.mjs');
  assert.notEqual(next.createContext, context.createContext);
  assert.deepEqual((await invoke(['spaces'], false, nextLauncher)).data, listed.data);
  await assert.rejects(invoke(['unbind', '--space-id', 'target'], false, stale), error => {
    assert.equal(JSON.parse((error as Error & { stdout: string }).stdout).status, 'CONTEXT_MISSING'); return true;
  });
  assert.deepEqual(service.store.spaces(bound.data.scopeId), listed.data.spaces);
  const removed = await invoke(['unbind', '--space-id', 'target'], false, nextLauncher);
  assert.equal(removed.status, 'UNBOUND'); assert.equal(removed.data.name, 'Existing');
  assert.deepEqual(removed.data.spaces, [{ spaceId: 'remaining', name: '' }, { spaceId: 'selected', name: 'Selected' }]);
  assert.deepEqual(service.store.binding(other.scopeId)?.spaceIds, ['target']);
  assert.equal((await invoke(['unbind', '--space-id', 'target'], false, nextLauncher)).status, 'NOT_BOUND');
  assert.equal((await invoke(['unbind', '--space-id', 'selected'], false, nextLauncher)).status, 'UNBOUND');
  assert.deepEqual((await invoke(['spaces'], false, nextLauncher)).data.spaces, [{ spaceId: 'remaining', name: '' }]);
  await writeFile(stale, await readFile(nextLauncher, 'utf8'));
  await service.createContext({ ...identity, turnKey: 'two', event: 'turn-end' });
  await assert.rejects(invoke(['unbind', '--space-id', 'remaining'], false, stale), error => {
    assert.equal(JSON.parse((error as Error & { stdout: string }).stdout).status, 'CONTEXT_MISSING'); return true;
  });
  assert.deepEqual(service.store.spaces(bound.data.scopeId), [{ spaceId: 'remaining', name: '' }]);
  await service.createContext({ ...identity, turnKey: 'three' });
  assert.equal((await invoke(['unbind', '--space-id', 'remaining'], true)).status, 'UNBOUND');
  assert.equal((await invoke(['spaces'], true)).status, 'EMPTY');
  assert.equal(await service.activation(identity), false);
  assert.equal(calls.length, callsBeforeLocal);
  assert.equal(service.store.rows('SELECT id FROM traces').length, 0);
  await service.createContext({ ...identity, turnKey: 'three', event: 'turn-end' });
  for (const args of [['--space-id', 'target'], ['spaces'], ['unbind', '--space-id', 'target']])
    await assert.rejects(execute(process.execPath, [stale, ...args], { env }), error => {
      assert.equal(JSON.parse((error as Error & { stdout: string }).stdout).status, 'CONTEXT_MISSING'); return true;
    });
});
