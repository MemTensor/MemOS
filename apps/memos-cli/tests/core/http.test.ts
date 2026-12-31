import { LOCAL_API_VERSION } from '../../src/runtime/revision.ts';
import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService, configureAgent, accountSpaces } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { request, createServer, type Server } from 'node:http';
import { PluginService as ProductionPluginService } from '../../src/server/service.ts';
import { memoryFilters, memoryPage, memorySpaces, scopedTopics, topicScope } from '../../src/server/memory-browser.ts';
import { defaultAdapterIds } from '../../src/adapters/registry.ts';

// http
{
  async function fixture(t: TestContext) {
   const dir = mkdtempSync(join(tmpdir(), 'pm-http-'));
   const service = new PluginService(dir), server = createLocalServer(service);
   server.listen(0, '127.0.0.1');
   await once(server, 'listening');
   t.after(async () => {
    await new Promise<void>(done => server.close(() => done()));
    service.close();
    rmSync(dir, { recursive: true });
   });
   const address = server.address();
   assert.ok(address && typeof address !== 'string');
   return { service, dir, base: `http://127.0.0.1:${address.port}` };
  }

  test('local API exposes config safely, creates projects, and rejects cross-origin mutations',async t=>{
   const { base } = await fixture(t);
   const health=await (await fetch(base+'/api/health')).json() as any;
   assert.equal(health.apiVersion,LOCAL_API_VERSION);assert.equal(health.pid,process.pid);assert.equal(typeof health.runtimeRevision,'string');assert.ok(health.runtimeRevision.length>0);
   let response=await fetch(base+'/api/config',{method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({apiKey:'private-value'})});const config=await response.json() as any;assert.equal(config.keyConfigured,true);assert.equal(config.apiKey,undefined);assert.equal(config.apiKeyLength,13);
   response=await fetch(base+'/api/projects',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:'Demo',root:'/demo'})});assert.equal(response.status,200);
   response=await fetch(base+'/api/projects',{method:'POST',headers:{'Content-Type':'application/json',Origin:'https://evil.example'},body:JSON.stringify({name:'Other',root:'/other'})});assert.equal(response.status,403);
   const state=await (await fetch(base+'/api/state')).json() as any;assert.equal(state.projects.length,1);
   assert.equal((await fetch(base+'/')).status,200);
   const translations=await fetch(base+'/i18n.js');assert.equal(translations.status,200);assert.match(translations.headers.get('content-type')??'',/javascript/);
   assert.equal((await fetch(base+'/topic-pager.js')).status,200);
   const markdown = await fetch(base+'/markdown-it.js');
   assert.equal(markdown.status,200);
   assert.match(markdown.headers.get('content-type') ?? '', /javascript/);
   assert.equal((await fetch(base+'/unknown.js')).status,404);
  });

  test('Viewer Space inventory reuses only a fresh complete account read and never renews authorization', async t => {
    t.mock.timers.enable({apis:['Date'], now:Date.now()});
    const {service,base} = await fixture(t);
    service.configure({baseUrl:'https://mock.invalid',apiKey:'fixture'});
    let calls = 0, rows = [{space_id:'b',space_name:'B'}, {space_id:'a',space_name:'A'}];
    let partial = false;
    service.personal.execute = async command => {
      assert.equal(command, 'space list');
      calls++;
      return {ok:true,status:'SUCCESS',data:{code:0,data:{list:rows,partial}},error:null};
    };
    const get = (query = '?cached=1') => fetch(base+'/api/memories/spaces'+query);
    assert.deepEqual(await (await get()).json(), {list:rows});
    const checked = service.spaceAccess.checkedAt;
    t.mock.timers.tick(59_999);
    assert.deepEqual(await (await get()).json(), {list:rows});
    assert.equal(service.spaceAccess.checkedAt, checked);
    assert.equal(calls, 1);
    service.spaceAccess.created('new','New');
    assert.deepEqual(await (await get()).json(), {list:[...rows,{space_id:'new',space_name:'New'}]});
    t.mock.timers.tick(1);
    rows = [{space_id:'a',space_name:'Renamed'}];
    assert.deepEqual(await (await get()).json(), {list:rows});
    assert.equal(calls, 2);
    assert.ok(service.spaceAccess.denied('b'));
    rows = [];
    assert.deepEqual(await (await get('')).json(), {list:[]});
    assert.deepEqual(await (await get()).json(), {list:[]});
    assert.equal(calls, 3);
    partial = true;
    assert.equal((await get('')).status,400);
    assert.equal((await get()).status,400);
    assert.equal(calls, 5);
    partial = false;
    await service.listSpaces({scope:'account'});
    assert.ok((await get()).ok);
    assert.equal(calls, 6);
    service.configure({apiKey:'changed'});
    rows = [{space_id:'different',space_name:'Different'}];
    assert.deepEqual(await (await get()).json(), {list:rows});
    assert.equal(calls, 7);
  });

  test('Viewer joins manual checks in flight and cannot return the old Space list during revocation', async t => {
    const {service} = await fixture(t);
    service.configure({baseUrl:'https://mock.invalid',apiKey:'fixture'});
    accountSpaces(service,'a');
    await service.spaceAccess.refresh();
    let release!: () => void;
    const ready = new Promise<void>(resolve => { release = resolve; });
    let calls = 0;
    service.personal.execute = async () => {
      calls++;
      await ready;
      return {ok:true,status:'SUCCESS',data:{code:0,data:{list:[]}},error:null};
    };
    const manual = service.listSpaces({scope:'account'});
    await t.waitFor(()=>assert.ok(service.spaceAccess.inFlight));
    const joined = memorySpaces(service, true);
    release();
    assert.ok((await manual).ok);
    assert.deepEqual(await joined,{list:[]});
    assert.equal(calls,1);
  });

  test('Viewer shares a Topic read only while pending and cancels it when the last reader leaves', async t => {
    const {service} = await fixture(t);
    service.configure({baseUrl:'https://mock.invalid',apiKey:'fixture'});
    accountSpaces(service,'a');
    await service.spaceAccess.refresh();
    const params = new URLSearchParams({space_id:'a'});
    const scope = await topicScope(service,params);
    assert.ok(scope);
    const pending: {signal:AbortSignal;done:()=>void}[] = [];
    service.cloud.call = async <T>(_endpoint: string, _data: unknown, _context?: unknown, options?: {signal?: AbortSignal}) => {
      const signal = options?.signal;
      assert.ok(signal);
      await new Promise<void>((resolve,reject)=>{
        pending.push({signal,done:resolve});
        signal.addEventListener('abort',()=>reject(signal.reason),{once:true});
      });
      return {total:1,topic_detail_list:[{id:'row'}]} as T;
    };
    const start = (signal:AbortSignal, page = 1) => scopedTopics(service, new URLSearchParams({space_id:'a',page:String(page)}), scope.etag, signal);
    const a = new AbortController(), b = new AbortController(), c = new AbortController();
    const first = start(a.signal);
    const other = start(b.signal);
    const separate = start(c.signal,2);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(pending.length,2);
    a.abort();
    assert.equal(pending[0]!.signal.aborted,false);
    c.abort();
    assert.equal(pending[1]!.signal.aborted,true);
    pending[0]!.done();
    await assert.rejects(first,{name:'AbortError'});
    await assert.rejects(separate,{name:'AbortError'});
    assert.deepEqual((await other)?.topic_detail_list,[{id:'row',space_id:'a'}]);
    const next = start(b.signal);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(pending.length,3);
    pending[2]!.done();
    assert.equal((await next)?.total,1);
  });

  test('Viewer scopes use local inventory and invalidate old readers on binding or access changes', async t => {
    const { service, base } = await fixture(t);
    const cloud = 'https://mock.invalid';
    service.configure({ baseUrl: cloud, apiKey: 'fixture' });
    const get = (path: string, tag?: string) => fetch(base + '/api/memories/' + path,
      { headers: tag ? { 'If-Match': tag } : {} });
    assert.equal((await get('topic-scope')).status, 409);
    const first = service.store.bindProject('First', '/first', 'b', cloud, 'qwen-code');
    const second = service.store.bindProject('Second', '/second', 'b', cloud, 'claude-code');
    accountSpaces(service, 'b', 'a');
    assert.ok((await service.spaceAccess.refresh()).ok);
    service.personal.execute = async () => { throw new Error('Unexpected Space refresh'); };
    const all = await get('topic-scope');
    assert.deepEqual(await all.json(), { spaces: [
      { space_id: 'a', space_name: '', project_roots: [] },
      { space_id: 'b', space_name: '', project_roots: ['/first', '/second'] },
    ] });
    const filter = new URLSearchParams({agent: 'qwen-code', project: first.id});
    const scope = 'topic-scope?' + filter;
    const response = await get(scope);
    assert.deepEqual(await response.json(), { spaces: [{ space_id: 'b', space_name: '', project_roots: ['/first', '/second'] }] });
    const tag = response.headers.get('ETag');
    assert.ok(tag);
    assert.equal((await get(scope, tag)).status, 204);
    assert.equal((await get('topic-scope', tag)).status, 412);
    assert.deepEqual(await (await get('topic-scope?agent=qwen-code&project=' + second.id)).json(), {spaces: []});

    const calls: unknown[] = [];
    let data: unknown = { total: 1, topic_detail_list: [{ id: 't' }] };
    service.cloud.call = async <T>(_endpoint: string, body: unknown) => { calls.push(body); return data as T; };
    const path = 'topics?' + filter;
    assert.equal((await get(path, tag)).status, 400);
    assert.equal((await get(path + '&space_id=a', tag)).status, 412);
    assert.equal(calls.length, 0);
    const page = path + '&space_id=b&from=2026-12-25';
    assert.deepEqual(await (await get(page, tag)).json(), { total: 1, current: 1, size: 10, pages: 1,
      topic_detail_list: [{id: 't', space_id: 'b'}] });
    assert.deepEqual(calls, [{ space_id: 'b', page: 1, size: 10,
      filter: { and: [{ update_time: { gte: '2026-12-24 16:00:00' } }] } }]);
    for (const bad of [{ total: 2 }, { current: 2 }, { size: 3 }, { space_id: 'a' }, { topic_detail_list: [{ id: 't', space_id: 'a' }] }]) {
      data = { total: 1, topic_detail_list: [{id: 't'}], ...bad };
      assert.equal((await get(page, tag)).status, 400);
    }

    for (const status of [401, 403, 500]) {
      service.cloud.call = async () => { throw Object.assign(new Error('Request failed'), {httpStatus: status}); };
      assert.equal((await get(page, tag)).status, status === 500 ? 400 : 412);
    }
    service.cloud.call = async <T>() => {
      service.store.unbind(first.scopeId, 'b');
      service.store.bind(first.scopeId, 'b', cloud);
      return { total: 0, topic_detail_list: [] } as T;
    };
    assert.equal((await get(page, tag)).status, 412);
    assert.equal((await get(scope, tag)).status, 412);
    const newTag = (await get(scope)).headers.get('ETag');
    assert.ok(newTag && newTag !== tag);
    service.cloud.call = async <T>() => {
      accountSpaces(service, 'a');
      await service.spaceAccess.refresh();
      return { total: 1, topic_detail_list: [{ id: 'secret' }] } as T;
    };
    assert.equal((await get(page, newTag)).status, 412);
    assert.equal((await get(scope, newTag)).status, 412);
    accountSpaces(service);
    assert.ok((await service.spaceAccess.refresh()).ok);
    assert.deepEqual(await (await get('topic-scope')).json(), {spaces: []});
    service.configure({ apiKey: 'different' });
    assert.equal((await get(scope, newTag)).status, 412);
  });

  test('a pre-upgrade Viewer can still read aggregate pages without If-Match or space_id', async t => {
    const { service, base } = await fixture(t);
    service.configure({ baseUrl:'https://mock.invalid', apiKey:'fixture' });
    accountSpaces(service, 'b', 'a');
    await service.spaceAccess.refresh();
    service.cloud.call = async <T>(_endpoint: string, raw: unknown) => {
      const {space_id} = raw as {space_id:string};
      return {total:1, topic_detail_list:[{id:'topic-' + space_id}]} as T;
    };
    const response = await fetch(base + '/api/memories/topics?page=2&size=1');
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), {current:2, size:1, total:2, pages:2,
      topic_detail_list:[{id:'topic-b',space_id:'b',space_name:'',project_roots:[]}]});
  });

  for (const scoped of [true, false]) test('closing a ' + (scoped ? 'scoped' : 'legacy') +
    ' Viewer page cancels cloud I/O without logging a timeout', { timeout: 5000 }, async t => {
    const { service, base } = await fixture(t);
    const cloud = createServer(req => req.resume());
    cloud.listen(0, '127.0.0.1');
    await once(cloud, 'listening');
    t.after(() => { cloud.closeAllConnections(); cloud.close(); });
    const address = cloud.address();
    assert.ok(address && typeof address !== 'string');
    service.configure({ baseUrl: 'http://127.0.0.1:' + address.port, apiKey: 'fixture' });
    accountSpaces(service, 'a');
    await service.spaceAccess.refresh();
    const tag = (await fetch(base + '/api/memories/topic-scope')).headers.get('ETag');
    assert.ok(tag);
    const controller = new AbortController();
    const started = once(cloud, 'request');
    const result = fetch(base + '/api/memories/topics' + (scoped ? '?space_id=a' : '?page=1&size=10'), {
      headers: scoped ? { 'If-Match': tag } : {}, signal: controller.signal,
    });
    const [, response] = await started;
    const closed = once(response, 'close');
    controller.abort();
    await assert.rejects(result, { name: 'AbortError' });
    await closed;
    assert.equal(service.store.cloudDiagnostics.list({endpoint: 'get/memory'}).total, 0);
  });

  test('Viewer can request only default integrations without narrowing the full adapter list', async t => {
   const { base, dir } = await fixture(t);
   const { PATH, HOME } = process.env;
   t.after(() => {
    if (PATH === undefined) delete process.env.PATH; else process.env.PATH = PATH;
    if (HOME === undefined) delete process.env.HOME; else process.env.HOME = HOME;
   });
   process.env.HOME = process.env.PATH = dir;
   const ids = async (query: string) => {
    const agents = await (await fetch(base + '/api/adapters' + query)).json() as { id: string }[];
    return agents.map(agent => agent.id);
   };
   const all = await ids('');
   assert.ok(all.includes('qwen-code'));
   assert.deepEqual(await ids('?defaultsOnly=1'), all.filter(id => defaultAdapterIds.includes(id)));
  });

  test('unsupported client protocols are rejected before business execution', async t => {
   const { base, service } = await fixture(t);
   const count = service.store.rows('SELECT * FROM projects').length;
   const response = await fetch(base + '/api/projects', { method: 'POST', headers: { 'Content-Type': 'application/json', 'x-memos-api-version': '999' }, body: JSON.stringify({ name: 'Rejected', root: '/rejected' }) });
   assert.equal(response.status, 426);
   assert.equal(service.store.rows('SELECT * FROM projects').length, count);
   const health = await (await fetch(base + '/api/health')).json() as any;
   assert.deepEqual(health.supportedApiVersions, [LOCAL_API_VERSION, 18]);
  });

  test('saving a cloud URL persists it and switches subsequent cloud requests including the path prefix', async t => {
   const { base, service } = await fixture(t);
   const requests: { url?: string; authorization?: string }[] = [];
   for (const prefix of ['/first/api', '/replacement/openmem/v1']) {
    const cloud = createServer((req, res) => {
     requests.push({ url: req.url, authorization: req.headers.authorization });
     res.setHeader('Content-Type', 'application/json');
     res.end(JSON.stringify({ code: 0, data: { space_id: 'fixture-space' } }));
    });
    cloud.listen(0, '127.0.0.1'); await once(cloud, 'listening');
    t.after(() => new Promise<void>(resolve => cloud.close(() => resolve())));
    const address = cloud.address(); assert.ok(address && typeof address !== 'string');
    const baseUrl = `http://127.0.0.1:${address.port}${prefix}`;
    const saved = await fetch(base + '/api/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ baseUrl, apiKey: 'fixture-key' }) });
    assert.equal(saved.status, 200);
    assert.equal((await saved.json() as any).baseUrl, baseUrl);
    assert.equal(JSON.parse(readFileSync(service.config.path, 'utf8')).baseUrl, baseUrl);
    assert.equal((await (await fetch(base + '/api/config')).json() as any).baseUrl, baseUrl);
    const probe = await fetch(base + '/api/connection-test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ spaceId: 'fixture-space' }) });
    assert.equal((await probe.json() as any).verified, true);
    assert.equal(requests.at(-1)!.url, prefix + '/get/space');
    assert.equal(requests.at(-1)!.authorization, 'Token fixture-key');
   }
   assert.equal(requests.length, 2);
   const previous = service.config.value.baseUrl;
   const invalid = await fetch(base + '/api/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ baseUrl: 'file:///tmp/invalid' }) });
   assert.equal(invalid.status, 400);
   assert.equal(service.config.value.baseUrl, previous);
  });

  test('Viewer domain changes append the standard API prefix once on the backend and reach the replacement host', async t => {
   const { base, service } = await fixture(t);
   const requests: string[] = [];
   const cloud = createServer((req, res) => {
    requests.push(req.url!);
    res.setHeader('Content-Type', 'application/json');
    res.end(JSON.stringify({ code: 0, data: { space_id: 'fixture-space' } }));
   });
   cloud.listen(0, '127.0.0.1'); await once(cloud, 'listening');
   t.after(() => new Promise<void>(resolve => cloud.close(() => resolve())));
   const address = cloud.address(); assert.ok(address && typeof address !== 'string');
   const domain = `http://127.0.0.1:${address.port}`, complete = domain + '/api/openmem/v1';
   for (const baseUrl of [domain, domain + '/', domain + '///', complete, complete + '/']) {
    const saved = await fetch(base + '/api/config', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ baseUrl, apiKey: 'fixture-key' }) });
    assert.equal(saved.status, 200);
    assert.equal((await saved.json() as any).baseUrl, complete);
    assert.equal(JSON.parse(readFileSync(service.config.path, 'utf8')).baseUrl, complete);
   }
   const probe = await fetch(base + '/api/connection-test', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ spaceId: 'fixture-space' }) });
   assert.equal((await probe.json() as any).verified, true);
   assert.deepEqual(requests, ['/api/openmem/v1/get/space']);
  });

  test('Viewer overview and session index never compute upload history or read global state', async t => {
   const { service, base } = await fixture(t);
   t.mock.method(service, 'bindingState', () => assert.fail('unexpected history statistics'));
   t.mock.method(service.store, 'state', () => assert.fail('unexpected global state'));
   const overview = await fetch(base+'/api/overview'), index = await fetch(base+'/api/session-index');
   assert.equal(overview.status,200); assert.equal(index.status,200);
   const summary = await overview.json() as any, catalog = await index.json() as any;
   assert.equal(summary.counts.sessions,catalog.sessions.length);
   assert.deepEqual(summary.recent,[]); assert.deepEqual(summary.attention,[]);
   assert.deepEqual(Object.keys(catalog).sort(),['bindings','projects','sessions']);
  });

  test('saved API Key is revealed only by the explicit local POST and never by public config', async t => {
   const { service, base } = await fixture(t);
   service.configure({ apiKey: 'fixture-visible-key' });
   for (const path of ['/api/config', '/api/config?reveal=true']) {
    const response = await fetch(base + path);
    assert.equal(JSON.stringify(await response.json()).includes('fixture-visible-key'), false);
   }
   const request = { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' };
   const revealed = await fetch(base + '/api/config/reveal-key', request);
   assert.equal(revealed.status, 200);
   assert.equal(revealed.headers.get('cache-control'), 'no-store');
   assert.deepEqual(await revealed.json(), { apiKey: 'fixture-visible-key' });
   assert.equal((await fetch(base + '/api/config/reveal-key')).status, 404);
   assert.equal((await fetch(base + '/api/config/reveal-key', { ...request, headers: { ...request.headers, Origin: 'https://other.example' } })).status, 403);
   assert.equal((await fetch(base + '/api/config/reveal-key', { ...request, body: '{"unexpected":true}' })).status, 400);
   assert.equal(service.config.value.apiKey, 'fixture-visible-key');
  });
}

// http-capacity
{
  async function fixture(t: TestContext) {
      const dir = mkdtempSync(join(tmpdir(), 'pm-http-capacity-'));
      const service = new ProductionPluginService(dir);
      const server = createLocalServer(service);
      server.listen(0, '127.0.0.1');
      await once(server, 'listening');
      t.after(async () => {
          server.closeAllConnections();
          await new Promise<void>(resolve => server.close(() => resolve()));
          service.close();
          rmSync(dir, { recursive: true });
      });
      const address = server.address();
      assert.ok(address && typeof address !== 'string');
      const base = 'http://127.0.0.1:' + address.port;
      const post = (path: string, body = '{}') => fetch(base + path, {
          method: 'POST', headers: { 'Content-Type': 'application/json' }, body,
      });
      return { service, server, base, post };
  }

  test('10 MiB is inclusive; declared and chunked oversized bodies never reach the handler', async t => {
      const { service, base, post } = await fixture(t);
      const calls = t.mock.method(service, 'event', () => ({}));
      const max = 10 * 1024 * 1024;
      const exact = JSON.stringify({ text: 'x'.repeat(max - 11) });
      assert.equal(Buffer.byteLength(exact), max);
      assert.equal((await post('/api/events', exact)).status, 200);
      const oversized = exact + ' ';
      assert.equal((await post('/api/events', oversized)).status, 413);
      const status = await new Promise<number | undefined>((resolve, reject) => {
          const req = request(base + '/api/events', {
              method: 'POST', headers: { 'content-type': 'application/json', 'transfer-encoding': 'chunked' },
          }, res => { res.resume(); resolve(res.statusCode); });
          req.setTimeout(3000, () => req.destroy(new Error('等待超限响应超时')));
          req.on('error', reject);
          req.write(exact);
          req.write(' '); // The server must decide before the final chunk arrives.
      });
      assert.equal(status, 413);
      assert.equal(calls.mock.callCount(), 1);
      assert.equal((await post('/api/events')).status, 200);
  });

  test('twenty in-flight searches leave business, hook and health endpoints available', async t => {
      const { service, base, post } = await fixture(t);
      let release!: () => void;
      const held = new Promise<void>(resolve => { release = resolve; });
      let requests = 0;
      t.mock.method(service, 'search', async () => {
          requests++;
          await held;
          return {};
      });
      const pending = Array.from({ length: 20 }, () => post('/api/search', JSON.stringify({context:'fixture-context',query:'held request'})));
      try {
          await t.waitFor(() => assert.equal(requests, 20));
          assert.equal((await fetch(base + '/api/config')).status, 200);
          assert.equal((await fetch(base + '/api/activation')).status, 200);
          assert.equal((await fetch(base + '/api/health')).status, 200);
      } finally {
          release();
          await Promise.all(pending);
      }
  });
}

// memory-browser
{
  async function listen(server: Server) {
      server.listen(0, '127.0.0.1');
      await once(server, 'listening');
      const address = server.address();
      assert.ok(address && typeof address !== 'string');
      return 'http://127.0.0.1:' + address.port;
  }

  test('memory browser forwards fresh account, topic and typed entry reads with independent pagination', async t => {
      const directory = mkdtempSync(join(tmpdir(), 'pm-memory-browser-'));
      const calls: { path: string; body: unknown }[] = [];
      let data: unknown;
      const cloud = createServer(async (req, res) => {
          let raw = '';
          for await (const part of req) raw += part;
          calls.push({ path: req.url!, body: JSON.parse(raw) });
          res.writeHead(200, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ code: 0, data }));
      });
      const baseUrl = await listen(cloud);
      const service = new PluginService(directory, { home: directory, codexRoots: [] });
      service.configure({ baseUrl, apiKey: 'fixture' });
      const local = createLocalServer(service), localUrl = await listen(local);
      t.after(async () => {
          await new Promise<void>(resolve => local.close(() => resolve()));
          await service.stop();
          await new Promise<void>(resolve => cloud.close(() => resolve()));
          rmSync(directory, { recursive: true, force: true });
      });
      const get = (path: string) => fetch(localUrl + '/api/memories/' + path);
      assert.deepEqual(await (await get('filters')).json(), { agents: [], agent_names: {}, projects: [], space_bindings: [] });
      const spaces = [{ space_id: 'space', space_name: 'Cloud' }];
      data = { list: spaces };
      assert.deepEqual(await (await get('spaces')).json(), { list: spaces });
      assert.deepEqual(calls.at(-1), { path: '/list/space', body: {} });
      const before = calls.length;
      const since = service.spaceAccess.revision;
      assert.deepEqual(await (await get('access?space_id=space&since=' + since)).json(), {current:true});
      assert.deepEqual(await (await get('access?space_id=space&since=' + (since + 1))).json(), {current:false});
      assert.equal(calls.length, before);

      const topic = { id: 'topic', topic_name: 'Topic' };
      data = { topic_detail_list: [topic], total: 2, current: 2, pages: 2, size: 1 };
      assert.deepEqual(await (await get('topics?space_id=space&page=2&size=1')).json(), data);
      assert.deepEqual(calls.at(-1), { path: '/get/memory', body: { space_id: 'space', page: 2, size: 1 } });
      data = { topic_detail_list: [{ ...topic, space_id: 'another-space' }], total: 1 };
      assert.equal((await get('topics?space_id=space')).ok, false);
      data = { topic_detail_list: [], total: 0 };
      assert.deepEqual(await (await get('topics?space_id=space')).json(), { topic_detail_list: [], total: 0, current: 1, pages: 0, size: 10 });

      const datePage = await get('topics?space_id=space&from=2024-02-29&to=2024-02-29');
      assert.equal(datePage.status, 200);
      assert.deepEqual(calls.at(-1)?.body, { space_id: 'space', page: 1, size: 10, filter: { and: [{
          update_time: { gte: '2024-02-28 16:00:00', lt: '2024-02-29 16:00:00' },
      }] } });
      for (const type of ['decision', 'experience', 'timeline']) {
          const entries = [{ id: type, content: 'Content' }];
          data = { entry_detail_list: entries, total: 7 };
          assert.deepEqual(await (await get('entries?topic_id=topic&type=' + type + '&page=2&size=3')).json(), {
              entry_detail_list: entries, total: 7, current: 2, size: 3, pages: 3,
          });
          assert.deepEqual(calls.at(-1), { path: '/get/memory', body: { topic_id: 'topic', type, page: 2, size: 3 } });
      }

      const count = calls.length;
      for (const path of ['topics?space_id=', 'entries?type=decision', 'entries?topic_id=topic&type=unknown',
          'topics?space_id=s&page=-1', 'topics?space_id=s&size=1.5', 'topics?space_id=s&size=51', 'topics?from=2023-02-29', 'topics?from=2026-01-01&to=2025-12-31'])
          assert.equal((await get(path)).status, 400);
      assert.equal(calls.length, count);

      data = { topic_detail_list: [], total: 0 };
      const invalid = await get('entries?topic_id=topic&type=decision');
      assert.equal(invalid.ok, false);
      assert.match((await invalid.json()).error, /category entry list/);
  });

  test('account topics projects only the requested global range and current-connection bindings', async t => {
      const directory = mkdtempSync(join(tmpdir(), 'pm-flat-topics-'));
      const service = new PluginService(directory, { home: directory, codexRoots: [] });
      t.after(async () => { await service.stop(); rmSync(directory, { recursive: true, force: true }); });
      const base = 'https://mock.invalid';
      service.configure({ baseUrl: base, apiKey: 'old' });
      service.store.bindProject('Previous', '/previous', 'b', base, 'codex-cli', '', false, { id: 'previous', name: 'Previous', root: '/previous' });
      service.configure({ apiKey: 'current' });
      const chatgpt = service.store.bindProject('Current', '/current', 'b', base, 'codex-cli', '', false, { id: 'current', name: 'Current', root: '/current' });
      const current = service.store.bindProject('Current', '/current', 'b', base, 'qwen-code');
      const secondProject = service.store.bindProject('Second', '/second', 'b', base, 'codex-cli', '', false, { id: 'second', name: 'Second', root: '/second' });
      const filters = memoryFilters(service);
      assert.deepEqual(filters.agents, ['codex-cli', 'qwen-code']);
      assert.deepEqual(filters.agent_names, { 'codex-cli': 'ChatGPT', 'qwen-code': 'Qwen Code' });
      assert.deepEqual(new Set(filters.space_bindings.map(binding => `${binding.space_id}/${binding.project_id}/${binding.agent_type}`)),
          new Set([`b/${chatgpt.id}/codex-cli`, `b/${current.id}/qwen-code`, `b/${secondProject.id}/codex-cli`]));
      assert.deepEqual(new Map(filters.projects.map(project => [project.id, project])), new Map([
          [chatgpt.id, { id: chatgpt.id, name: 'Current', root: '/current', agent_types: ['codex-cli'] }],
          [current.id, { id: current.id, name: 'Current', root: '/current', agent_types: ['qwen-code'] }],
          [secondProject.id, { id: secondProject.id, name: 'Second', root: '/second', agent_types: ['codex-cli'] }],
      ]));

      const counts: Record<string, number> = { a: 4, b: 12, c: 1 };
      let reads: string[] = [];
      let switchAccount = false;
      service.personal.execute = async () => ({ ok: true, status: 'SUCCESS', error: null, data: {
          code: 0, data: { list: ['c', 'b', 'a'].map(space_id => ({ space_id, space_name: space_id.toUpperCase() })) },
      } });
      assert.ok((await service.spaceAccess.refresh()).ok);
      service.personal.execute = async () => { throw new Error('Viewer pagination must reuse the synchronized inventory'); };
      service.cloud.call = async <T>(_endpoint: string, raw: unknown) => {
          const { space_id, page, size } = raw as { space_id: string; page: number; size: number };
          reads.push(space_id + ':' + page);
          const total = counts[space_id]!;
          if (switchAccount) service.configure({ apiKey: 'different-account' });
          return { total, topic_detail_list: Array.from({ length: Math.min(size, Math.max(0, total - (page - 1) * size)) }, (_, i) => ({
              id: space_id + ((page - 1) * size + i),
          })) } as T;
      };
      const topics = (page: number) => memoryPage(service, new URLSearchParams({ page: String(page), size: '3' }), 'topics');
      const second = await topics(2);
      assert.deepEqual(second, { total: 17, current: 2, size: 3, pages: 6, topic_detail_list: [
          { id: 'a3', space_id: 'a', space_name: 'A', project_roots: [] },
          { id: 'b0', space_id: 'b', space_name: 'B', project_roots: ['/current', '/second'] },
          { id: 'b1', space_id: 'b', space_name: 'B', project_roots: ['/current', '/second'] },
      ] });
      assert.deepEqual(reads, ['a:1', 'a:2', 'b:1', 'c:1']);
      reads = [];
      const fourth = await topics(4);
      assert.deepEqual((fourth.topic_detail_list as { id: string }[]).map(t => t.id), ['b5', 'b6', 'b7']);
      assert.deepEqual(reads, ['a:1', 'b:1', 'b:2', 'b:3', 'c:1']);
      const selectors: Record<string, unknown>[] = [];
      const underlying = service.cloud.call;
      service.cloud.call = async <T>(endpoint: string, body: unknown) => {
          selectors.push(body as Record<string, unknown>);
          return underlying<T>(endpoint, body);
      };
      const filtered = (filter: Record<string, string>) => memoryPage(service, new URLSearchParams({ page: '2', size: '3', ...filter }), 'topics');
      const matches = await filtered({ agent: 'qwen-code', project: current.id, to: '2026-12-10' });
      assert.equal(matches.total, 12);
      assert.deepEqual((matches.topic_detail_list as {id: string}[]).map(t => t.id), ['b3', 'b4', 'b5']);
      assert.deepEqual(selectors, [1, 2].map(page => ({ page, size: 3, space_id: 'b',
          filter: { and: [{ update_time: { lt: '2026-12-10 16:00:00' } }] } })));
      selectors.length = 0;
      assert.equal((await filtered({ agent: 'qwen-code', project: secondProject.id })).total, 0);
      assert.equal((await filtered({ agent: 'unknown' })).total, 0);
      assert.equal(selectors.length, 0);
      switchAccount = true;
      await assert.rejects(topics(1), /Cloud connection configuration changed/);
  });
}

// overview-http
{
  function overview(text: string) {
      return { topic_detail_list: [{ id: 'topic', topic_name: 'Fixture topic', topic_summary: text, topic_description: text }] };
  }

  async function fixture(t: TestContext) {
      const directory = mkdtempSync(join(tmpdir(), 'pm-overview-http-'));
      let reads = 0;
      const searchRequests: Record<string, unknown>[] = [];
      let overviewText = 'cached overview';
      let failedSpace: string | undefined;
      const cloud = createServer(async (request, response) => {
          const chunks: Buffer[] = [];
          for await (const chunk of request) chunks.push(Buffer.from(chunk));
          const body = JSON.parse(Buffer.concat(chunks).toString('utf8') || '{}');
          const endpoint = request.url?.split('/').slice(-2).join('/');
          let data: unknown;
          if (endpoint === 'list/space') data = ['space-a','space-b','space'].map(space_id => ({ space_id }));
          else if (endpoint === 'get/memory') {
              reads++;
              if (failedSpace === '*' || failedSpace === body.space_id) {
                  failedSpace = undefined;
                  response.writeHead(503, { 'Content-Type': 'application/json' });
                  response.end(JSON.stringify({ code: 50004, message: 'fixture overview unavailable', data: null }));
                  return;
              }
              data = { topic_detail_list: [{ ...overview(overviewText).topic_detail_list[0], id: 'topic:' + body.space_id }] };
          } else if (endpoint === 'search/memory') {
              searchRequests.push(body);
              data = { project_detail_list: { topics: body.query === 'missing' ? [{ topic_name: 'title only' }] : [
                  { id: 'shared', content: '摘要\n第一行\n第二行', decisions: ['private metadata'],
                      sources: [{conversation_id: 'source-chat', message_id: 'private-message'}], history: [{content: 'private-history'}] },
                  { id: 'shared', content: '只有描述' },
              ], decisions: [], experiences: [], timelines: [], episodes: [], messages: [] } };
          } else { response.writeHead(404); response.end(); return; }
          response.writeHead(200, { 'Content-Type': 'application/json' });
          response.end(JSON.stringify({ code: 0, data }));
      });
      cloud.listen(0, '127.0.0.1'); await once(cloud, 'listening');
      const cloudAddress = cloud.address(); assert.ok(cloudAddress && typeof cloudAddress !== 'string');
      const service = new PluginService(directory, { home: directory, codexRoots: [] });
      service.configure({ baseUrl: `http://127.0.0.1:${cloudAddress.port}/api/openmem/v1`, apiKey: 'fixture-key' });
      const server = createLocalServer(service); server.listen(0, '127.0.0.1'); await once(server, 'listening');
      const address = server.address(); assert.ok(address && typeof address !== 'string');
      t.after(async () => {
          await new Promise<void>(resolve => server.close(() => resolve()));
          service.close();
          await new Promise<void>(resolve => cloud.close(() => resolve()));
          rmSync(directory, { recursive: true, force: true });
      });
      const post = async (path: string, body: unknown) => {
          const response = await fetch(`http://127.0.0.1:${address.port}/api/${path}`, {
              method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body), signal: AbortSignal.timeout(2000),
          });
          const result = { http: response.status, body: await response.json() as any };
          if (path === 'create-context') configureAgent(directory, (body as any).agentType);
          return result;
      };
      const start = (nativeSessionId: string) => post('events', { agentType: 'qwen-code', nativeSessionId, cwd: '/fixture/project', event: 'session-start' });
      const bind = async (spaceId = 'space') => {
          const result = await post('projects', { agentType: 'qwen-code', root: '/fixture/project', spaceId });
          assert.equal(result.http, 200, JSON.stringify(result.body));
          return result.body;
      };
      const expire = () => service.store.db.prepare('UPDATE project_overviews SET fetchedAt=?').run(new Date(Date.now() - 7 * 60 * 60 * 1000).toISOString());
      const refresh = (spaceId = 'space') => service['refreshOverview'](service.store.memory.resolve('qwen-code', '/fixture/project')!.id, spaceId);
      return { service, post, start, bind, expire, refresh, url: `http://127.0.0.1:${address.port}`, directory, reads: () => reads, searchRequests,
          failNextOverview: (spaceId = '*') => { failedSpace = spaceId; },
          setOverview: (text: string) => { overviewText = text; } };
  }

  test('an explicit overview refresh updates each successful Space independently', async t => {
      const f = await fixture(t);
      await f.bind('space-a'); await f.bind('space-b');
      await Promise.all([f.refresh('space-a'), f.refresh('space-b')]);
      f.expire();
      const scope = f.service.store.memory.resolve('qwen-code', '/fixture/project')!.id;
      const beforeA = f.service.store.row('SELECT * FROM project_overviews WHERE spaceId=?', 'space-a');
      const beforeB = f.service.store.row('SELECT * FROM project_overviews WHERE spaceId=?', 'space-b');
      f.failNextOverview('space-a'); f.setOverview('fresh second Space');
      await Promise.all([f.refresh('space-a'), f.refresh('space-b')]);
      assert.equal(f.service.store.projectOverviewContent(scope), '- cached overview\n\n- fresh second Space');
      assert.deepEqual(f.service.store.row('SELECT * FROM project_overviews WHERE spaceId=?', 'space-a'), beforeA);
      const nextB = f.service.store.row('SELECT * FROM project_overviews WHERE spaceId=?', 'space-b')!;
      assert.equal(nextB.content, '- fresh second Space');
      assert.notEqual(nextB.fetchedAt, beforeB!.fetchedAt);
      assert.equal(f.reads(), 4);
  });
}
