import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createServer, type Server } from 'node:http';
import { once } from 'node:events';
import { mkdtempSync, rmSync, writeFileSync, readFileSync, existsSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService, configureAgent, Store } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { Configuration, connectionIdentity } from '../../src/config/config.ts';
import { run, type Request } from '../../src/cli/run.ts';
import { spawn } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { PersonalCloud } from '../../src/cloud/personal.ts';

// personal-server
{
  async function fixture(t: TestContext) {
      const directory = mkdtempSync(join(tmpdir(), 'pm-personal-server-'));
      const calls: { path: string; body: Record<string, any>; authorization?: string }[] = [];
      const cloud = createServer(async (req, res) => {
          const chunks = [];
          for await (const chunk of req) chunks.push(chunk);
          const body = JSON.parse(Buffer.concat(chunks).toString() || '{}');
          calls.push({ path: req.url!, body, authorization: req.headers.authorization });
          res.setHeader('Content-Type', 'application/json');
          res.end(JSON.stringify({ code: 0, data: req.url?.endsWith('/add/message')
              ? { success: true, task_id: 'personal-task' } : { memory_detail_list: [{ id: 'memory', memory: 'personal fact', metadata: { private: 'hidden' }, sources: [{ id: 'source' }] }] } }));
      });
      cloud.listen(0, '127.0.0.1'); await once(cloud, 'listening');
      const address = cloud.address(); assert.ok(address && typeof address !== 'string');
      const service = new PluginService(directory, { home: directory, codexRoots: [] });
      configureAgent(directory, 'qwen-code');
      // These fixtures exercise explicit commands without automatic Space creation.
      t.mock.method(service['automaticSpace'], 'ensure', async () => {});
      service.configure({ apiKey: 'fixture-key', baseUrl: `http://127.0.0.1:${address.port}/api/openmem/v1` });
      const local = createLocalServer(service); local.listen(0, '127.0.0.1'); await once(local, 'listening');
      const localAddress = local.address(); assert.ok(localAddress && typeof localAddress !== 'string');
      t.after(async () => {
          await new Promise<void>(resolve => local.close(() => resolve()));
          await service.stop();
          await new Promise<void>(resolve => cloud.close(() => resolve()));
          rmSync(directory, { recursive: true, force: true });
      });
      const post = async (path: string, body: unknown) => {
          const response = await fetch(`http://127.0.0.1:${localAddress.port}${path}`, { method: 'POST',
              headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
          return await response.json() as any;
      };
      return { service, calls, post, directory };
  }

  test('personal commands travel through local server with shared URL and Key with independent responses', async t => {
      const f = await fixture(t);
      const result = await f.post('/api/personal-memory', { command: 'list', input: { page: 2, size: 3 } });
      assert.equal(result.ok, true, JSON.stringify(result));
      assert.equal(f.calls[0]?.path, '/api/openmem/v1/get/memory');
      assert.equal(f.calls[0]?.authorization, 'Token fixture-key');
      assert.deepEqual(f.calls[0]?.body, { user_id: 'memos-cli', page: 2, size: 3 });
      assert.equal(result.data.data.memory_detail_list[0].memory, 'personal fact');
  });

  test('unbound host search and add use personal memory while stale contexts and explicit Spaces never fall back', async t => {
      const f = await fixture(t);
      const identity = { agentType: 'qwen-code', nativeSessionId: 'host-session', cwd: f.directory, event: 'turn-start', turnKey: 'one' };
      const { createContext: context } = await f.service.createContext(identity);
      f.service.configure({ uploadUserId: 'Alice' });
      const search = await f.post('/api/search', { context, query: 'fact' });
      assert.equal(search.ok, true, JSON.stringify(search));
      assert.deepEqual(search.data, { content: 'Memories (1)\n- [personal memory_id="memory"] personal fact' });
      const add = await f.post('/api/add', { context, text: 'remember' });
      assert.equal(add.ok, true, JSON.stringify(add));
      assert.equal(add.data.taskId, 'personal-task');
      for (const { body } of f.calls) {
          assert.equal(body.user_id, 'Alice');
          assert.equal('space_ids' in body, false);
          assert.equal('allow_memory_view' in body, false);
      }
      assert.equal(Object.hasOwn(f.calls[0]!.body, 'conversation_id'), false);
      assert.equal(Object.hasOwn(f.calls[0]!.body, 'agent_id'), false);
      assert.equal(f.calls[1]!.body.conversation_id, 'qwen-code:host-session');
      assert.equal(f.calls[1]!.body.agent_id, 'qwen-code');
      const count = f.calls.length;
      assert.equal((await f.post('/api/add', { context, text: 'bad', spaceId: 'unbound' })).ok, false);
      await f.service.createContext({ ...identity, turnKey: 'two' });
      assert.equal((await f.post('/api/search', { context, query: 'stale' })).status, 'CONTEXT_MISSING');
      assert.equal(f.calls.length, count);
  });

  test('a bound project lists project topics without personal-memory requests', async t => {
      const f = await fixture(t);
      f.service.store.bindProject('Project', f.directory, 'space', f.service.config.value.baseUrl, 'qwen-code');
      const { createContext: context } = await f.service.createContext({ agentType: 'qwen-code', nativeSessionId: 'bound', cwd: f.directory, event: 'turn-start', turnKey: 'one' });
      const reads: unknown[] = [];
      t.mock.method(f.service.cloud, 'call', async (endpoint: string, body: unknown) => {
          reads.push({ endpoint, body });
          return { topic_detail_list: [{ id: 'topic' }], total: 1 };
      });
      const result = await f.post('/api/personal-memory', { command: 'list', input: {}, context });
      assert.equal(result.ok, true);
      assert.deepEqual(result.data, { topic_detail_list: [{ id: 'topic', space_id: 'space' }], total: 1, current: 1, size: 10, pages: 1 });
      assert.deepEqual(reads, [{ endpoint: 'get/memory', body: { space_id: 'space', page: 1, size: 10 } }]);
      assert.deepEqual(f.calls, []);
  });

  test('a project connection failure does not become personal search', async t => {
      const f = await fixture(t);
      f.service.store.bindProject('Project', f.directory, 'space', f.service.config.value.baseUrl, 'qwen-code');
      const { createContext: context } = await f.service.createContext({ agentType: 'qwen-code', nativeSessionId: 'bound', cwd: f.directory, event: 'turn-start', turnKey: 'one' });
      await f.post('/api/search', { context, query: 'project' });
      assert.deepEqual(f.calls, []);
  });

  test('fixed user upgrade preserves same-account bindings and restartability without acquiring other connections', async t => {
      const directory = mkdtempSync(join(tmpdir(), 'pm-user-upgrade-'));
      t.after(() => rmSync(directory, { recursive: true, force: true }));
      const config = new Configuration(directory, { env: {}, home: directory });
      config.update({ apiKey: 'fixture-key', baseUrl: 'http://localhost/project' });
      config.value.userId = 'legacy-user';
      const oldIdentity = connectionIdentity(config.value);
      const store = new Store(join(directory, 'memory.sqlite'), config, directory);
      const { scopeId } = store.bindProject('Legacy', directory, 'space', config.value.baseUrl, 'qwen-code');
      assert.equal(store.binding(scopeId)!.connectionId, oldIdentity);
      store.close();
      writeFileSync(config.path, JSON.stringify(config.value));
      const service = new PluginService(directory, { home: directory, codexRoots: [] });
      configureAgent(directory, 'qwen-code');
      // These fixtures exercise explicit commands without automatic Space creation.
      t.mock.method(service['automaticSpace'], 'ensure', async () => {});
      assert.equal(service.config.value.userId, 'memos-cli');
      assert.equal(service.store.binding(scopeId)!.connectionId, connectionIdentity(service.config.value));
      assert.ok(service.store.memory.get(scopeId)?.enabledAt);
      assert.equal(JSON.parse(readFileSync(config.path, 'utf8')).identityMigration, undefined);
      assert.ok(existsSync(join(directory, 'memory.sqlite.before-memos-cli-user.sqlite')));
      await service.stop();
      const reloaded = new PluginService(directory, { home: directory, codexRoots: [] });
      assert.equal(reloaded.store.binding(scopeId)!.connectionId, connectionIdentity(reloaded.config.value));
      await reloaded.stop();
  });

  test('personal deletion and KB mutations distinguish expiry before dispatch from an in-flight write', async t => {
      const f = await fixture(t);
      const commands = [
          ['delete', { memory_ids: ['test-memory'] }],
          ['kb create', { knowledgebase_name: 'test' }],
          ['kb remove', { knowledgebase_id: 'test' }],
          ['kb add-file', { knowledgebase_id: 'test', file: [{ content: 'test' }] }],
          ['kb delete-file', { knowledgebase_id: 'test', file_ids: ['f'] }],
      ] as const;
      for (const [command, input] of commands) {
          const identity = { agentType: 'qwen-code', nativeSessionId: command, cwd: f.directory, event: 'turn-start', turnKey: 'one' };
          const { createContext: context } = await f.service.createContext(identity);
          let sent = 0;
          f.service.personal.execute = async () => {
              sent++;
              await f.service.createContext({ ...identity, turnKey: 'two' });
              return { ok: true, status: 'SUCCESS', data: { result: 'source-turn response' }, error: null };
          };
          const body = { command, input, context };
          const inFlight = await f.post('/api/personal-memory', body);
          assert.equal(inFlight.status, 'UNCERTAIN', command);
          assert.equal(inFlight.data, null, 'do not return the old turn’s response');
          assert.equal((await f.post('/api/personal-memory', body)).status, 'CONTEXT_MISSING', command);
          assert.equal(sent, 1, command);
      }
  });

  test('a turn change after a personal write preserves the known receipt without retrying', async t => {
      const f = await fixture(t);
      const identity = { agentType: 'qwen-code', nativeSessionId: 'changing', cwd: f.directory, event: 'turn-start', turnKey: 'one' };
      const { createContext: context } = await f.service.createContext(identity);
      f.service.personal.execute = async () => {
          await f.service.createContext({ ...identity, turnKey: 'two' });
          return { ok: true, status: 'ACCEPTED', data: { code: 0, data: { task_id: 'known-task', success: true } }, error: null };
      };
      const result = await f.post('/api/add', { context, text: 'fact' });
      assert.equal(result.status, 'UNCERTAIN');
      assert.equal(result.data.taskId, 'known-task');
      assert.equal(result.data.response.data.task_id, 'known-task');
  });
}

// personal-cli
{
  function recorder() {
      const calls: Array<{ path: string; body: any }> = [];
      const request: Request = async <T>(path: string, body: unknown) => {
          calls.push({ path, body });
          return { ok: true, status: 'SUCCESS', data: { code: 0, data: {} }, error: null } as T;
      };
      return { calls, request };
  }

  test('invalid CLI fields never contact the local service', async () => {
      const { calls, request } = recorder();
      for (const args of [
          ['list', '--page', '0'], ['list', '--size', 'NaN'], ['chat', 'a', '--query', 'b'],
          ['kb', 'get-file', '--file-ids', '[1]'], ['kb', 'add-file', '--kb-id', 'kb', '--files', '{}'],
          ['search', 'q', '--user-id', 'other'], ['add', 'x', '--space-id', 'unbound'],
          ['config', 'get'], ['config', 'show', 'extra'], ['init'], ['status', 'a', 'b'],
          ['list', '--topic-id', 'topic'], ['list', '--type', 'decision'], ['correct', '--memory-id', 'm'],
          ['status', 'task', '--format', 'xml'],
      ]) assert.equal((await run(args, request, {})).ok, false, args.join(' '));
      assert.deepEqual(calls, []);
  });

  async function listen(server: Server) {
      server.listen(0, '127.0.0.1');
      await once(server, 'listening');
      const address = server.address();
      assert.ok(address && typeof address !== 'string');
      return `http://127.0.0.1:${address.port}`;
  }

  test('real CLI subprocesses send stdin and KB JSON via local server and support format/help/admin', { timeout: 15000 }, async t => {
      const directory = mkdtempSync(join(tmpdir(), 'personal-cli-http-'));
      const cloudRequests: Array<{ url: string; body: Record<string, unknown> }> = [];
      const cloud = createServer(async (req, res) => {
          let text = '';
          for await (const chunk of req) text += chunk;
          cloudRequests.push({ url: req.url!, body: JSON.parse(text || '{}') });
          res.setHeader('Content-Type', 'application/json');
          res.end(JSON.stringify({ code: 0, data: req.url === '/add/message'
              ? { success: true, task_id: 'stdin-task', status: 'running' }
              : ['/get/memory', '/search/memory'].includes(req.url!) ? { memory_detail_list: [{ id: 'personal-item', memory: 'fixture' }] }
              : { file_ids: ['file-one'] } }));
      });
      const cloudUrl = await listen(cloud);
      const service = new PluginService(directory, { home: directory, codexRoots: [] });
      configureAgent(directory, 'copilot-cli');
      t.mock.method(service['automaticSpace'], 'ensure', async () => {});
      service.configure({ baseUrl: cloudUrl, apiKey: 'fixture-key' });
      const local = createLocalServer(service);
      const localUrl = await listen(local);
      t.after(async () => {
          await Promise.all([local, cloud].map(server => new Promise<void>(resolve => server.close(() => resolve()))));
          await service.stop();
          rmSync(directory, { recursive: true, force: true });
      });
      const cli = fileURLToPath(new URL('../../src/cli/index.ts', import.meta.url));
      async function invoke(args: string[], stdin?: string, extraEnv: NodeJS.ProcessEnv = {}, expectedCode = 0) {
          const proc = spawn(process.execPath, [cli, ...args], {
              cwd: directory,
              env: { PATH: process.env.PATH, MEMOS_PM_URL: localUrl, MEMOS_PM_DATA_DIR: directory, ...extraEnv },
              stdio: ['pipe', 'pipe', 'pipe'],
          });
          let stdout = '', stderr = '';
          proc.stdout.on('data', chunk => stdout += chunk);
          proc.stderr.on('data', chunk => stderr += chunk);
          proc.stdin.end(stdin);
          const [code] = await once(proc, 'close');
          assert.equal(code, expectedCode, stderr + stdout);
          return stdout;
      }
      const add = JSON.parse(await invoke(['add', '--input', '-', '--format', 'json'], JSON.stringify({ messages: [{ role: 'user', content: 'stdin material' }] })));
      assert.equal(add.data.data.task_id, 'stdin-task');
      assert.deepEqual(cloudRequests[0], { url: '/add/message', body: { messages: [{ role: 'user', content: 'stdin material' }], user_id: 'memos-cli' } });
      const kb = JSON.parse(await invoke(['kb', 'add-file', '--kb-id', 'kb-one', '--files', '["https://example.invalid/file"]']));
      assert.deepEqual(kb.data.data.file_ids, ['file-one']);
      assert.deepEqual(cloudRequests[1], { url: '/add/knowledgebase-file', body: { knowledgebase_id: 'kb-one', file: [{ content: 'https://example.invalid/file' }] } });
      const text = await invoke(['list', '--format', 'text']);
      assert.ok(text.includes('personal-item'));
      assert.equal(JSON.parse(text).ok, undefined);
      const requestCount = cloudRequests.length;
      const help = await invoke(['kb', 'add-file', '--help']);
      assert.ok(help.includes('memos kb add-file --kb-id'));
      assert.equal(cloudRequests.length, requestCount);
      const config = JSON.parse(await invoke(['config', 'get', 'platform.base_url', '--format', 'json']));
      assert.equal(config.data.value, cloudUrl);
      assert.equal(cloudRequests.length, requestCount);
      const source = { agentType: 'copilot-cli', nativeSessionId: 'host-personal-search', nativeTurnId: 'host-turn', cwd: directory, event: 'turn-start' as const };
      const context = await service.createContext(source);
      const hostEnv = { COPILOT_AGENT_SESSION_ID: source.nativeSessionId, MEMOS_PM_BIND_CONTEXT: context.createContext };
      const search = JSON.parse(await invoke(['search', 'host query', '--limit', '3', '--include-preference', 'false'], undefined, hostEnv));
      assert.equal(search.status, 'FOUND');
      const hostWrite = cloudRequests.at(-1)!;
      assert.equal(hostWrite.url, '/search/memory');
      assert.equal(hostWrite.body.memory_limit_number, 3);
      assert.equal(hostWrite.body.include_preference, false);
      assert.equal(Object.hasOwn(hostWrite.body, 'conversation_id'), false);
      assert.equal(Object.hasOwn(hostWrite.body, 'agent_id'), false);
      assert.equal(hostWrite.body.user_id, 'memos-cli');
      service.store.bindProject('fixture', directory, 'project-space', service.config.value.baseUrl, source.agentType);
      const beforeRejectedSearch = cloudRequests.length;
      const project = JSON.parse(await invoke(['search', 'host query', '--limit', '3'], undefined, hostEnv, 1));
      assert.equal(project.status, 'INVALID_QUERY');
      assert.equal(cloudRequests.length, beforeRejectedSearch);
  });

  test('host personal search options remain on the verified search route and are not retried on project rejection', async () => {
      const calls: Array<{ path: string; body: unknown }> = [];
      let rejected = false;
      const request: Request = async <T>(path: string, body: unknown) => {
          calls.push({ path, body });
          return (path === '/api/bind-context' ? { context: 'verified-context' }
              : rejected ? { ok: false, status: 'INVALID_QUERY', data: null, error: { message: '项目暂不支持这些选项' } }
              : { ok: true, status: 'FOUND', data: { content: 'personal memory' }, error: null }) as T;
      };
      const env = { COPILOT_AGENT_SESSION_ID: 'host-session', MEMOS_PM_BIND_CONTEXT: 'verified-context' };
      const args = ['search', 'query', '--limit', '3', '--include-preference', 'false', '--preference-limit', '2', '--knowledgebase-ids', '["kb"]', '--filter', '{"tag":"fixture"}'];
      assert.equal((await run(args, request, env)).status, 'FOUND');
      const expected = [
          { path: '/api/bind-context', body: { agentType: 'copilot-cli', nativeSessionId: 'host-session', context: 'verified-context' } },
          { path: '/api/search', body: { context: 'verified-context', query: 'query', options: { memory_limit_number: 3, include_preference: false, preference_limit_number: 2, knowledgebase_ids: ['kb'], filter: { tag: 'fixture' } } } },
      ];
      assert.deepEqual(calls, expected);
      calls.length = 0; rejected = true;
      assert.equal((await run(args, request, env)).status, 'INVALID_QUERY');
      assert.deepEqual(calls, expected);
      calls.length = 0;
      for (const options of [['--limit', '0'], ['--include-preference', 'invalid'], ['--knowledgebase-ids', '[1]'], ['--limit', '2', '--memory-limit-number', '3']])
          assert.equal((await run(['search', 'q', ...options], request, env)).ok, false);
      assert.deepEqual(calls, []);
  });
}

// personal-cloud
{
  async function setup(t: TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-personal-cloud-'));
    const calls: { url: string; method: string; authorization?: string; body: Record<string, any> }[] = [];
    let reply = (_url: string, _auth: string | undefined): {status: number; body: unknown} => ({status: 200, body: {code: 0, data: {memory_detail_list: []}}});
    const server = createServer(async (req, res) => {
      let raw = ''; for await (const part of req) raw += part;
      calls.push({url: req.url!, method: req.method!, authorization: req.headers.authorization, body: raw ? JSON.parse(raw) : undefined});
      const response = reply(req.url!, req.headers.authorization);
      res.writeHead(response.status, {'Content-Type': 'application/json'}); res.end(JSON.stringify(response.body));
    });
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    const config = new Configuration(directory);
    Object.assign(config.value, {baseUrl: `http://127.0.0.1:${address.port}/api/openmem/v1`, apiKey: 'fixture-private-key'});
    const client = new PersonalCloud(config);
    t.after(async () => { client.close(); await new Promise<void>(resolve => server.close(() => resolve())); rmSync(directory, {recursive:true,force:true}); });
    return {client, calls, config, respond(fn: typeof reply) { reply = fn; }};
  }

  test('all personal and knowledge-base routes preserve cloud CLI wire fields and defaults', async t => {
    const f = await setup(t);
    const messages = [{role:'user',content:'hello',chat_time:'2026-12-08T01:02:03Z'}];
    f.respond(()=>({status:200,body:{code:0,data:{success:true,task_id:'receipt'}}}));
    const cases: [string,Record<string,unknown>,string,Record<string,unknown>][] = [
      ['add',{messages,conversation_id:'s'},'/add/message',{messages,conversation_id:'s',user_id:'memos-cli'}],
      ['extract',{messages,conversation_id:'s'},'/extract/memory',{messages,conversation_id:'s',user_id:'memos-cli',extraction_types:['memory','preference']}],
      ['messages',{conversation_id:'s'},'/get/message',{conversation_id:'s',user_id:'memos-cli',message_limit_number:20}],
      ['status',{task_id:'receipt'},'/get/status',{task_id:'receipt'}],
      ['feedback',{feedback_content:'fix',conversation_id:'s'},'/add/feedback',{feedback_content:'fix',conversation_id:'s',user_id:'memos-cli'}],
      ['delete',{memory_ids:['m']},'/delete/memory',{memory_ids:['m']}],
      ['delete',{all:true},'/delete/memory',{user_id:'memos-cli'}],
      ['rerank',{query:'q',documents:['a','b'],top_n:1},'/rerank',{query:'q',documents:['a','b'],top_n:1,model:'memos-reranker-0.6b'}],
      ['chat',{query:'q',conversation_id:'s'},'/chat',{query:'q',conversation_id:'s',user_id:'memos-cli',memory_limit_number:9,preference_limit_number:9}],
      ['kb create',{knowledgebase_name:'k'},'/create/knowledgebase',{knowledgebase_name:'k'}],
      ['kb remove',{knowledgebase_id:'k'},'/delete/knowledgebase',{knowledgebase_id:'k'}],
      ['kb add-file',{knowledgebase_id:'k',file:[{content:'https://example.invalid/a'}]},'/add/knowledgebase-file',{knowledgebase_id:'k',file:[{content:'https://example.invalid/a'}]}],
      ['kb get-file',{file_ids:['f']},'/get/knowledgebase-file',{file_ids:['f']}],
      ['kb list-file',{knowledgebase_id:'k'},'/get/knowledgebase-file',{knowledgebase_id:'k',page:1,page_size:20}],
      ['kb delete-file',{knowledgebase_id:'k',file_ids:['f']},'/delete/knowledgebase-file',{knowledgebase_id:'k',file_ids:['f']}],
    ];
    for (const [command,input,path,body] of cases) {
      const result = await f.client.execute(command,input); assert.equal(result.ok,true,command);
      const call = f.calls.at(-1)!; assert.equal(call.method,'POST'); assert.equal(call.url,'/api/openmem/v1'+path); assert.deepEqual(call.body,body,command);
    }
  });

  test('a rename while reading personal memory discards the prior user response', async t => {
    const f = await setup(t);
    f.respond(() => {
      f.config.update({uploadUserId:'Bob', baseUrl:f.config.value.baseUrl, apiKey:f.config.value.apiKey});
      return {status:200, body:{code:0,data:{memory_detail_list:[{memory:'prior user'}]}}};
    });
    const result = await f.client.execute('list',{});
    assert.equal(result.status,'UNAVAILABLE');
    assert.equal(result.data,null);
    assert.equal(f.calls.length,1);
  });

  test('personal operations and fallback probe use the latest username, including delete-all', async t => {
    const f = await setup(t);
    f.respond(url => url.endsWith('/ping') || url.endsWith('/ping/')
      ? {status:404,body:{code:404}} : {status:200,body:{code:0,data:{success:true,task_id:'id',message_detail_list:[]}}});
    const conversation_id = 'test', messages = [{role:'user',content:'test'}];
    for (const uploadUserId of ['Alice', 'Bob']) {
      f.config.update({uploadUserId, baseUrl:f.config.value.baseUrl, apiKey:f.config.value.apiKey});
      const start = f.calls.length;
      for (const [command, input] of [
        ['search',{query:'test'}], ['list',{}], ['add',{messages,conversation_id}], ['messages',{conversation_id}],
        ['extract',{messages,conversation_id}], ['feedback',{conversation_id,feedback_content:'test'}],
        ['chat',{conversation_id,query:'test'}], ['delete',{all:true}],
      ] as const) assert.equal((await f.client.execute(command,input)).ok,true,command);
      assert.ok((await f.client.probe()).ok);
      const requests = f.calls.slice(start).filter(c => c.method === 'POST');
      assert.deepEqual(requests.map(c => c.body.user_id), Array(9).fill(uploadUserId));
    }
  });

  test('invalid or project-only inputs are rejected before cloud requests', async t => {
    const f=await setup(t);
    for(const [command,input] of [
      ['search',{query:'q',conversation_id:'s',space_ids:['project']}], ['list',{user_id:'other'}], ['status',{task_id:''}],
      ['delete',{}], ['delete',{all:true,memory_ids:['m']}], ['rerank',{query:'q',documents:[]}],
      ['kb add-file',{knowledgebase_id:'k',file:['not-normalized']}], ['messages',{conversation_id:'s',message_limit_number:-1}],
      ['correct',{memory_id:'m'}], ['search',{}], ['list',{size:0}],
    ] as [string,Record<string,unknown>][]) {
      const result=await f.client.execute(command,input); assert.equal(result.ok,false,command); assert.equal(result.status,'INVALID_INPUT',command);
    }
    assert.equal(f.calls.length,0);
  });

  test('business errors and malformed responses fail without leaking the key or retrying mutations', async t => {
    const f=await setup(t);
    f.respond(()=>({status:200,body:{code:400,message:'bad fixture-private-key'}}));
    const failure=await f.client.execute('add',{conversation_id:'s',messages:[{role:'user',content:'x'}]});
    assert.equal(failure.ok,false); assert.ok(!JSON.stringify(failure).includes('fixture-private-key')); assert.equal(f.calls.length,1);
    f.respond(()=>({status:200,body:{}}));
    const uncertain=await f.client.execute('add',{conversation_id:'s',messages:[{role:'user',content:'x'}]});
    assert.equal(uncertain.status,'UNCERTAIN'); assert.equal(f.calls.length,2);
  });

  test('add and feedback require a nonempty task receipt and preserve uncertain responses', async t => {
    const f = await setup(t);
    for(const [command,input] of [
      ['add',{messages:[{role:'user',content:'x'}],conversation_id:'s'}],
      ['feedback',{feedback_content:'fix',conversation_id:'s'}],
    ] as [string,Record<string,unknown>][]) {
      for(const task_id of [undefined,'',' ']) {
        const response = {code:0,data:{success:true,...(task_id === undefined ? {} : {task_id})}};
        f.respond(()=>({status:200,body:response}));
        const result=await f.client.execute(command,input);
        assert.equal(result.ok,false,command); assert.equal(result.status,'UNCERTAIN',command);
        assert.deepEqual(result.data,response); assert.match(result.error!.message,/task_id/);
      }
      const response={code:0,data:{success:true,task_id:'receipt'}};
      f.respond(()=>({status:200,body:response}));
      const result=await f.client.execute(command,input);
      assert.equal(result.ok,true); assert.equal(result.status,'ACCEPTED'); assert.deepEqual(result.data,response);
    }
    assert.equal(f.calls.length,8,'missing receipts must never trigger a second submission');
  });

  test('both cloud clients use the configured auth mode without replaying denied calls', async t => {
    const f = await setup(t);
    const { CloudClient } = await import('../../src/cloud/client.ts');
    const project = new CloudClient(f.config);
    t.after(() => project.close());
    for (const [mode, key, expected] of [
      ['token','fixture-key','Token fixture-key'],
      ['bearer','fixture-key','Bearer fixture-key'],
      ['bearer','Bearer fixture-key','Bearer fixture-key'],
      ['none','',undefined],
    ] as const) {
      Object.assign(f.config.value,{authMode:mode,apiKey:key});
      for (const status of [401,403]) {
        const first = f.calls.length;
        f.respond(()=>({status,body:{code:123,message:'denied'}}));
        const response = await f.client.execute('show',{memory_id:'entry'});
        assert.equal(response.status,status===401?'UNAUTHENTICATED':'FORBIDDEN');
        await assert.rejects(project.call('get/space',{space_id:'A'}),{httpStatus:status,businessCode:123});
        assert.deepEqual(f.calls.slice(first).map(call=>call.authorization),[expected,expected]);
      }
    }
  });

  test('engineering task envelopes retain valid statuses and reject a mismatched task', async t => {
    const f=await setup(t);
    for(const status of ['running','completed','failed']) {
      const response={code:0,data:{task_id:'task',status}};
      f.respond(()=>({status:200,body:response}));
      const result=await f.client.execute('status',{task_id:'task'});
      assert.equal(result.ok,true,JSON.stringify(response)); assert.equal(result.status,status==='failed'?'TASK_FAILED':'SUCCESS'); assert.deepEqual(result.data,response);
    }
    f.respond(()=>({status:200,body:{code:0,data:{task_id:'wrong-task',status:'completed'}}}));
    assert.equal((await f.client.execute('status',{task_id:'task'})).ok,false);
  });
}
