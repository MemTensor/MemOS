import { captureUploads } from '../helpers/capture-uploads.ts';
import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdtempSync, rmSync, mkdirSync, symlinkSync, realpathSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { accountSpaces, PluginService, configureAgent } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

// dialog-bind
{
  async function fixture(t: TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-dialog-bind-'));
    const service = new PluginService(directory, { home: directory, codexRoots: [] });
    t.mock.method(service['automaticSpace'], 'ensure', async () => {});
    service.configure({ apiKey: 'fixture-key' }); accountSpaces(service, 'existing','extra');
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
}

// dialog-unbind
{
  async function fixture(t: TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-dialog-unbind-'));
    const service = new PluginService(directory, {home:directory,codexRoots:[]});
    let cloudCalls = 0;
    service.cloud.call = async () => { cloudCalls++; throw new Error('unbind must stay local'); };
    const server = createLocalServer(service); server.listen(0,'127.0.0.1'); await once(server,'listening');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    t.after(async () => {
      await new Promise<void>(resolve=>server.close(()=>resolve())); service.close();
      rmSync(directory,{recursive:true,force:true});
    });
    const post = async (body:unknown) => {
      const response = await fetch(`http://127.0.0.1:${address.port}/api/unbind-project`, {
        method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body),
      });
      return {httpStatus:response.status,...await response.json() as any};
    };
    const identity={agentType:'qwen-code',nativeSessionId:'dialog',cwd:'/work/dialog',event:'turn-start',turnKey:'first'};
    const context=(await service.createContext(identity)).createContext;
    const bind=(root:string,agentType:string,spaceId:string,name='')=>service.store.bindProject(root.split('/').at(-1)!,root,spaceId,service.config.value.baseUrl,agentType,name);
    return {service,post,identity,context,bind,cloudCalls:()=>cloudCalls};
  }

  test('dialog unbind covers all Agents in the exact directory and protects parent and nested roots',async t=>{
    const {service,post,identity,bind,cloudCalls}=await fixture(t);
    const parent=bind('/work',identity.agentType,'same','父项目');
    const child=bind(identity.cwd,identity.agentType,'same','当前项目');
    const otherAgent=bind(identity.cwd,'claude-code','same','另一个 Agent');
    const nested=await service.createContext({...identity,nativeSessionId:'nested',cwd:identity.cwd+'/src'});
    assert.equal((await post({context:nested.createContext,spaceId:'same'})).status,'NOT_BOUND');
    assert.deepEqual(service.store.spaces(child.scopeId),[{spaceId:'same',name:'当前项目'}]);
    const current=await service.createContext({...identity,nativeSessionId:'current'});
    assert.equal((await post({context:current.createContext,spaceId:'same'})).status,'UNBOUND');
    assert.deepEqual(service.store.spaces(child.scopeId),[]);
    assert.deepEqual(service.store.spaces(parent.scopeId),[{spaceId:'same',name:'父项目'}]);
    assert.deepEqual(service.store.spaces(otherAgent.scopeId),[]);
    bind(identity.cwd,identity.agentType,'same','当前项目');
    service.store.createProject('未绑定子项目',identity.cwd+'/src');
    const unbound=await service.createContext({...identity,nativeSessionId:'unbound',cwd:identity.cwd+'/src/deeper'});
    assert.equal((await post({context:unbound.createContext,spaceId:'same'})).status,'NOT_BOUND');
    assert.deepEqual(service.store.spaces(child.scopeId),[{spaceId:'same',name:'当前项目'}]);
    assert.equal(cloudCalls(),0);
  });
}

// space-list-scope
{
  async function fixture(t: test.TestContext, agentType = 'qwen-code') {
      const home = mkdtempSync(join(tmpdir(), 'pm-space-scope-'));
      const service = new PluginService(home, { home, codexRoots: [] });
      const server = createLocalServer(service);
      server.listen(0, '127.0.0.1'); await once(server, 'listening');
      const address = server.address(); assert.ok(address && typeof address !== 'string');
      t.after(async () => {
          await new Promise<void>(resolve => server.close(() => resolve()));
          await service.stop(); rmSync(home, { recursive: true, force: true });
      });
      let cloudCalls = 0;
      service.personal.execute = async () => {
          cloudCalls++;
          return { ok: true, status: 'SUCCESS', data: { code: 0, data: { list: [{ space_id: 'account-only' }] } }, error: null };
      };
      const bind = (root: string, agent: string, id: string, name = '') => service.store.bindProject(root, root, id, service.config.value.baseUrl, agent, name);
      const source = { agentType, nativeSessionId: 'source', cwd: '/project', turnKey: 'one', event: 'turn-start' };
      bind(source.cwd, source.agentType, 'shared');
      bind(source.cwd, 'claude-code', 'shared', 'Shared');
      bind(source.cwd, 'claude-code', 'other-agent', 'Other');
      bind('/project-other', source.agentType, 'outside');
      const context = (await service.createContext(source)).createContext;
      const calls: { path: string; body: unknown; headers: Record<string, string> }[] = [];
      const request = async <T>(path: string, body: unknown, headers: Record<string, string> = {}) => {
          calls.push({ path, body, headers });
          const response = await fetch(`http://127.0.0.1:${address.port}${path}`, { method: 'POST', headers: { 'Content-Type': 'application/json', ...headers }, body: JSON.stringify(body) });
          return await response.json() as T;
      };
      return { service, source, context, bind, request, calls, url: `http://127.0.0.1:${address.port}`, home, cloudCalls: () => cloudCalls };
  }

  test('account discovery supplies verified access and the name for Cursor binding and local project listing', async t => {
      const f = await fixture(t, 'cursor-cli');
      const headers = { 'x-memos-context': f.context };
      const spaceId = 'space-from-account';
      const data = { code: 0, data: { list: [{ space_id: spaceId, space_name: 'testpm' }], total: 1 } };
      let requests = 0;
      f.service.personal.execute = async command => {
          requests++;
          assert.equal(command, 'space list');
          return { ok: true, status: 'SUCCESS', data, error: null };
      };
      const account = await f.request<any>('/api/spaces/list', { scope: 'account' }, headers);
      assert.deepEqual(account.data, data);
      const bind = () => f.request<any>('/api/bind-project', { context: f.context, spaceId });
      const result = await bind();
      assert.equal(result.status, 'BOUND');
      assert.equal(result.data.spaceName, 'testpm');
      assert.equal((await bind()).data.spaceName, 'testpm');
      const local = await f.request<any>('/api/spaces/list', { scope: 'project' }, headers);
      assert.deepEqual(local.data.spaces.find((row: any) => row.spaceId === spaceId), { spaceId, name: 'testpm' });
      assert.equal(requests, 1);
  });

  test('Viewer account list fills old bindings across Agents, refreshes renames and preserves binding boundaries', async t => {
      const f = await fixture(t);
      f.bind('/another', 'cursor-cli', 'shared');
      const before = () => f.service.store.rows("SELECT objectId,spaceId,boundAt,status FROM bindings WHERE spaceId='shared' ORDER BY objectId");
      const original = before();
      const names = () => f.service.store.rows("SELECT DISTINCT name FROM bindings WHERE spaceId='shared'").map(row => row.name);
      const list = [{ space_id: 'shared', space_name: 'testpm' }, { space_id: 'other-agent', space_name: 'Other' }];
      f.service.personal.execute = async () => ({ ok: true, status: 'SUCCESS', data: { code: 0, data: list }, error: null });
      const response = await fetch(f.url + '/api/memories/spaces');
      assert.deepEqual(await response.json(), { list });
      assert.deepEqual(names(), ['testpm']);
      list[0]!.space_name = 'renamed';
      await f.service.listSpaces({ scope: 'account' });
      assert.deepEqual(names(), ['renamed']);
      list[0]!.space_name = '  ';
      await f.service.listSpaces({ scope: 'account' });
      assert.deepEqual(names(), ['renamed']);
      assert.deepEqual(before(), original);
      assert.equal(f.service.store.row("SELECT name FROM bindings WHERE spaceId='other-agent'")?.name, 'Other');
  });

  test('Space names stay with their cloud connection and late responses are discarded', async t => {
      const f = await fixture(t);
      const result = { ok: true, status: 'SUCCESS', data: { code: 0, data: { list: [{ space_id: 'shared', space_name: 'First' }] } }, error: null };
      f.service.personal.execute = async () => result;
      await f.service.listSpaces({ scope: 'account' });
      f.service.personal.execute = async () => {
          f.service.configure({ apiKey: 'second-key' });
          return result;
      };
      assert.equal((await f.service.listSpaces({ scope: 'account' })).status, 'UNAVAILABLE');
      const other = f.bind('/second', 'cursor-cli', 'shared');
      assert.deepEqual(f.service.store.spaces(other.scopeId), [{ spaceId: 'shared', name: '' }]);
      result.data.data.list[0]!.space_name = 'Second';
      f.service.personal.execute = async () => result;
      await f.service.listSpaces({ scope: 'account' });
      assert.deepEqual(f.service.store.spaces(other.scopeId), [{ spaceId: 'shared', name: 'Second' }]);
      assert.equal(f.service.store.row("SELECT name FROM bindings WHERE spaceId='shared' AND objectId<>?", other.scopeId)?.name, 'First');
  });

  test('a failed name refresh rolls back without hiding a successful cloud list', async t => {
      const f = await fixture(t);
      const data = { code: 0, data: { list: [{ space_id: 'shared', space_name: 'New' }] } };
      f.service.personal.execute = async () => ({ ok: true, status: 'SUCCESS', data, error: null });
      f.service.store.db.exec("CREATE TRIGGER blocked_refresh BEFORE UPDATE OF name ON bindings BEGIN SELECT RAISE(ABORT,'fixture name refresh'); END");
      assert.deepEqual((await f.service.listSpaces({ scope: 'account' })).data, data);
      assert.equal(f.service.store.row("SELECT 1 FROM space_names WHERE spaceId='shared'"), undefined);
      assert.equal(f.service.store.row("SELECT COUNT(*) AS n FROM bindings WHERE spaceId='shared' AND name='New'")?.n, 0);
  });

  test('server validates scope and host context without falling back to cloud', async t => {
      const f = await fixture(t);
      assert.equal((await f.request<any>('/api/spaces/list', { scope: 'project' })).status, 'CONTEXT_MISSING');
      assert.equal((await f.request<any>('/api/spaces/list', { scope: 'wrong' })).status, 'INVALID_INPUT');
      assert.equal((await f.request<any>('/api/spaces/list', { scope: 'project', context: f.context })).status, 'INVALID_INPUT');
      await f.service.createContext({ ...f.source, turnKey: 'two' });
      assert.equal((await f.request<any>('/api/spaces/list', { scope: 'project' }, { 'x-memos-context': f.context })).status, 'CONTEXT_MISSING');
      assert.equal(f.cloudCalls(), 0);
  });

  test('dialog unbind removes a directory Space from all Agent associations atomically', async t => {
      const f = await fixture(t);
      f.service.store.db.exec(`CREATE TRIGGER fail_second_unbind BEFORE DELETE ON bindings
        WHEN OLD.spaceId='shared' AND (SELECT count(*) FROM bindings WHERE spaceId='shared')=1
        BEGIN SELECT RAISE(ABORT,'fixture failure'); END`);
      const input = { context: f.context, spaceId: 'shared' };
      assert.equal((await f.request<any>('/api/unbind-project', input)).status, 'UNAVAILABLE');
      assert.equal(f.service.store.rows("SELECT * FROM bindings WHERE spaceId='shared'").length, 2);
      f.service.store.db.exec('DROP TRIGGER fail_second_unbind');
      assert.equal((await f.request<any>('/api/unbind-project', input)).status, 'UNBOUND');
      assert.equal(f.service.store.rows("SELECT * FROM bindings WHERE spaceId='shared'").length, 0);
      const other = await f.request<any>('/api/unbind-project', { context: f.context, spaceId: 'other-agent' });
      assert.equal(other.status, 'UNBOUND'); assert.deepEqual(other.data.spaces, []);
      assert.equal(f.service.store.rows("SELECT * FROM bindings WHERE spaceId='outside'").length, 1);
  });

  test('project lookup normalizes a host directory alias before reading bindings', async t => {
      const f = await fixture(t);
      const directory = join(f.home, 'real'); mkdirSync(directory);
      const root = realpathSync(directory), alias = join(f.home, 'alias'); symlinkSync(root, alias, 'dir');
      f.bind(root, 'claude-code', 'aliased-space');
      const context = (await f.service.createContext({ ...f.source, nativeSessionId: 'alias', cwd: alias })).createContext;
      const result = await f.request<any>('/api/spaces/list', { scope: 'project' }, { 'x-memos-context': context });
      assert.equal(result.data.root, root);
      assert.deepEqual(result.data.spaces, [{ spaceId: 'aliased-space', name: '' }]);
  });
}
