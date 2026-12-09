import { captureUploads } from '../helpers/capture-uploads.ts';
import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService, configureAgent } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

async function fixture(t: TestContext) {
  const directory = mkdtempSync(join(tmpdir(), 'pm-dialog-bind-'));
  const service = new PluginService(directory, { home: directory, codexRoots: [] });
  t.mock.method(service['automaticSpace'], 'ensure', async () => {});
  service.configure({ apiKey: 'fixture-key' });
  const calls: string[] = [];
  service.cloud.call = async endpoint => {
    calls.push(endpoint);
    throw new Error('cloud offline');
  };
  const server = createLocalServer(service); server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  t.after(async () => {
    await new Promise<void>(resolve => server.close(() => resolve())); service.close();
    rmSync(directory, { recursive: true, force: true });
  });
  const post = async (path: string, body: unknown) => {
    const response = await fetch(`http://127.0.0.1:${address.port}/api/${path}`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
    });
    return { httpStatus: response.status, ...await response.json() as any };
  };
  const identity = { agentType: 'qwen-code', nativeSessionId: 'dialog', cwd: '/work/dialog', event: 'turn-start', turnKey: 'first' };
  const context = (await post('create-context', identity)).createContext;
  configureAgent(directory, identity.agentType);
  return { service, post, calls, identity, context };
}

test('binding, viewing local bindings, and unbinding operate offline without cloud metadata', async t => {
  const { service, post, calls, context } = await fixture(t);
  const bound = await post('bind-project', { context, spaceId: 'existing' });
  assert.equal(bound.status, 'BOUND');
  const { scopeId } = bound.data;
  assert.equal((await post('bind', { objectId: scopeId, spaceId: 'other' })).httpStatus, 200);
  assert.deepEqual((await service.projectSpaces(scopeId)).map(s => s.spaceId), ['existing', 'other']);
  assert.equal((await post('unbind-project', { context, spaceId: 'other' })).status, 'UNBOUND');
  assert.equal((await post('unbind-project', { context, spaceId: 'other' })).status, 'NOT_BOUND');
  assert.deepEqual(calls, []);
});

test('dialog binding enforces the twenty-space limit before another cloud request', async t => {
  const { service, post, calls, context } = await fixture(t);
  const first = await post('bind-project', { context, spaceId: 'existing' });
  for (let index = 1; index < 20; index++) service.store.bind(first.data.scopeId, `local-${index}`, service.config.value.baseUrl);
  const before = calls.length;
  const result = await post('bind-project', { context, spaceId: 'extra' });
  assert.equal(result.status, 'UNAVAILABLE');
  assert.match(result.error.message, /不能超过20个/);
  assert.equal(calls.length, before);
  assert.equal((await post('bind-project', { context, spaceId: 'existing' })).status, 'ALREADY_BOUND');
});

for (const target of [
  { cwd: '/work/dialog/sub', root: '/work/dialog' },
  { cwd: '/work/dialog/nested/sub', root: '/work/dialog/nested' },
  { cwd: '/work/independent', root: '/work/independent' },
]) {
  test(`dialog space operations agree on the project for ${target.cwd} without a business session`, async t => {
    const { service, post, identity } = await fixture(t);
    service.store.bindProject('Parent', '/work/dialog', 'parent-space', service.config.value.baseUrl, identity.agentType);
    service.store.bindProject('Nested', '/work/dialog/nested', 'nested-space', service.config.value.baseUrl, identity.agentType);
    const other = service.store.bindProject('Other Agent', target.root, 'other-agent-space', service.config.value.baseUrl, 'copilot-cli');
    const context = (await post('create-context', { ...identity, nativeSessionId: 'subdirectory', cwd: target.cwd })).createContext;
    assert.equal(service.store.row('SELECT id FROM sessions WHERE nativeSessionId=?', 'subdirectory'), undefined);
    const listed = await post('project-spaces', { context });
    assert.equal(listed.data.root, target.root);
    const bound = await post('bind-project', { context, spaceId: 'added' });
    assert.equal(bound.status, 'BOUND');
    assert.equal(bound.data.root, listed.data.root);
    service.cloud.call = async endpoint => {
      if (endpoint === 'create/space') return { space_id: 'created' } as any;
      assert.equal(endpoint, 'get/memory');
      return { topic_detail_list: [] } as any;
    };
    const created = await post('create', { context, name: 'Created', domain: '编程' });
    assert.equal(created.status, 'CREATED');
    assert.equal(created.data.root, listed.data.root);
    assert.equal(created.data.scopeId, bound.data.scopeId);
    const unbound = await post('unbind-project', { context, spaceId: 'added' });
    assert.equal(unbound.status, 'UNBOUND');
    assert.equal(unbound.data.root, listed.data.root);
    assert.deepEqual(service.store.spaces(other.scopeId).map(space => space.spaceId), ['other-agent-space']);
    assert.equal((await post('project-spaces', { context })).data.root, listed.data.root);
  });
}

test('dialog space operations retain the business session project when a nested project is registered later', async t => {
  const { service, post, identity } = await fixture(t);
  service.store.bindProject('Parent', identity.cwd, 'parent-space', service.config.value.baseUrl, identity.agentType);
  const source = { ...identity, nativeSessionId: 'anchored', cwd: identity.cwd + '/nested/sub' };
  service.store.registerSession(source);
  service.store.bindProject('Nested', identity.cwd + '/nested', 'nested-space', service.config.value.baseUrl, identity.agentType);
  const context = (await post('create-context', source)).createContext;
  assert.equal((await post('project-spaces', { context })).data.root, identity.cwd);
  assert.equal((await post('bind-project', { context, spaceId: 'added' })).data.root, identity.cwd);
});

test('a newly bound space receives the next complete round while the original target keeps current business', async t => {
  const { service, post, identity } = await fixture(t);
  const original = await service.bindProject({ root: identity.cwd, agentType: identity.agentType, spaceId: 'existing' });
  const time = new Date().toISOString();
  const current = { ...identity, turnKey: 'business' };
  const context = (await post('create-context', { ...current, createdAt: time })).createContext;
  const record = (id: string, content: string, role: string, turnKey: string, timestamp: string) => ({
    sourceId: id, nativeTurnId: turnKey, raw: { role, content, timestamp }, message: { role, content },
  });
  await service.event({ ...current, event: 'turn-start', records: [record('business-user', '业务任务', 'user', current.turnKey, time)] });
  assert.equal((await post('bind-project', { context, spaceId: 'extra' })).status, 'BOUND');
  const { uploads, call } = captureUploads();
  service.cloud.call = call;
  await service.event({ ...current, event: 'turn-end', records: [record('business-answer', '业务结果', 'assistant', current.turnKey, time)] });
  await service.sync();
  assert.deepEqual(uploads.map(upload => upload.space_ids), [[original.spaceId]]);
  assert.deepEqual(uploads[0]!.messages.map(message => message.content), ['业务任务', '业务结果']);
  const next = { ...identity, turnKey: 'next' }, nextTime = new Date(Date.now() + 2000).toISOString();
  await post('create-context', { ...next, createdAt: nextTime });
  await service.event({ ...next, event: 'turn-start', records: [record('next-user', '下轮任务', 'user', next.turnKey, nextTime)] });
  await service.event({ ...next, event: 'turn-end', records: [record('next-answer', '下轮结果', 'assistant', next.turnKey, nextTime)] });
  await service.sync();
  assert.equal(uploads.length, 3);
  assert.deepEqual(uploads.filter(upload => upload.space_ids.includes('extra')).map(upload => upload.messages.map(message => message.content)), [['下轮任务', '下轮结果']]);
});
