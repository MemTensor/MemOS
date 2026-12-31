import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Configuration } from '../../src/config/config.ts';
import { CloudClient, type CloudFailure } from '../../src/cloud/client.ts';
import { PluginService, Store, seedLegacyBatch } from '../helpers/configured-service.ts';
import { cloudMessages } from '../../src/cloud/message-ids.ts';
import { filterUploadTraces, sourceMessageId } from '../../src/storage/upload-filter.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { type Message } from '../../src/adapters/types.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import { PersonalCloud } from '../../src/cloud/personal.ts';

// cloud-protocol
{
  async function setup(t: TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-protocol-'));
    const calls: { url: string; method: string; headers: Record<string, unknown>; body: any }[] = [];
    let response: { status: number; body: unknown } = { status: 200, body: { code: 0, data: {} } };
    const server = createServer(async (req, res) => {
      let raw = ''; for await (const part of req) raw += part;
      calls.push({ url: req.url!, method: req.method!, headers: req.headers, body: raw ? JSON.parse(raw) : undefined });
      res.writeHead(response.status, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(response.body));
    });
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    const config = new Configuration(directory);
    config.update({ baseUrl: `http://127.0.0.1:${address.port}/api/openmem/v1/`, apiKey: 'fixture-secret' });
    const failures: CloudFailure[] = [], client = new CloudClient(config, failure => failures.push(failure));
    t.after(async () => { await new Promise<void>(resolve => server.close(() => resolve())); rmSync(directory, { recursive: true, force: true }); });
    return { calls, config, client, failures, respond(data: unknown, code = 0, status = 200, extra = {}) { response = { status, body: { code, data, ...extra } }; } };
  }

  test('cloud errors keep status and retry policy without echoing response fields', async t => {
    const f = await setup(t), personal = new PersonalCloud(f.config, e => f.failures.push(e), f.client);
    t.after(() => { personal.close(); f.client.close(); });
    const marker = 'private-echo-fixture';
    const post = t.mock.method(f.client.searches, 'post', async () => Response.json({
      code: marker, reason: marker, message: 'insufficient quota ' + marker, data: { text: marker },
    }, { status: 429 }));
    await assert.rejects(f.client.call('search/memory', {}), (e: any) => {
      assert.equal(e.httpStatus, 429);
      assert.ok(![e.message, e.cause?.message, JSON.stringify(e)].join(' ').includes(marker));
      return true;
    });
    const result = await personal.execute('search', { query: 'question' });
    assert.equal(result.error?.httpStatus, 429);
    assert.equal(post.mock.callCount(), 2);
    assert.equal(f.failures.length, 2);
    assert.ok(f.failures.every(e => e.responseBody === null));
    assert.ok(!JSON.stringify([f.failures, result]).includes(marker));
  });

  test('legacy cloud diagnostics cannot re-export echoed text', async t => {
    const { DatabaseSync } = await import('node:sqlite');
    const { CloudDiagnostics } = await import('../../src/storage/diagnostics.ts');
    const db = new DatabaseSync(':memory:');
    t.after(() => db.close());
    const diagnostics = new CloudDiagnostics(db, ':memory:');
    diagnostics.record({ endpoint:'get/status', method:'POST', kind:'http', message:'old', httpStatus:400,
      businessCode:40001, responseBody:'legacy-echo', context:{} });
    assert.ok(!JSON.stringify(db.prepare('SELECT * FROM cloud_diagnostics').all()).includes('legacy-echo'));
    db.exec("UPDATE cloud_diagnostics SET responseBody='legacy-echo', message='legacy-echo', reason='legacy-echo'");
    const list = diagnostics.list();
    assert.equal(list.items[0]!.businessCode, 40001);
    assert.ok(!JSON.stringify([list, diagnostics.detail(list.items[0]!.id), diagnostics.export()]).includes('legacy-echo'));
  });

  test('search recovers on the second or third attempt, and stops at the first success', async t => {
    const { client, config } = await setup(t);
    const personal = new PersonalCloud(config, undefined, client);
    t.after(() => personal.close());
    let calls = 0;
    t.mock.method(client.searches, 'post', async () => {
      calls++;
      if (calls === 1 || calls === 3) throw new TypeError('connection reset');
      if (calls === 4) return Response.json({ code: 503 }, { status: 503 });
      return Response.json({ code: 0, data: { memory_detail_list: [],
        project_detail_list: { topics: [], decisions: [], experiences: [], timelines: [], episodes: [], messages: [] } } });
    });
    assert.deepEqual(await client.call('search/memory', {}), { content: '' });
    assert.equal(calls, 2);
    assert.equal((await personal.execute('search', { query: 'question' })).ok, true);
    assert.equal(calls, 5);
  });

  test('personal search retries temporary failures, but not quota, invalid requests or empty results', async t => {
    const f = await setup(t), personal = new PersonalCloud(f.config);
    t.after(() => personal.close());
    const search = () => personal.execute('search', { query: 'question' });
    f.respond(null, 503, 503, { message: 'busy fixture-secret' });
    const failed = await search();
    assert.equal(f.calls.length, 3);
    assert.equal(failed.error?.httpStatus, 503);
    assert.match(failed.error!.message, /HTTP 503$/);
    f.respond(null, 40305, 429);
    assert.equal((await search()).ok, false);
    f.respond(null, 400, 400);
    assert.equal((await search()).ok, false);
    f.respond({ memory_detail_list: [] });
    assert.equal((await search()).ok, true);
    assert.equal(f.calls.length, 6);
  });

  test('search respects the original deadline and never replays a write or a cancelled search', async t => {
    const { client } = await setup(t);
    let calls = 0;
    const abort = new AbortController();
    const limited = async () => {
      calls++;
      if (calls === 3) abort.abort();
      return Response.json({ code: 429, message: 'slow down' }, { status: 429, headers: { 'Retry-After': '5' } });
    };
    t.mock.method(client.writes, 'post', limited);
    t.mock.method(client.searches, 'post', limited);
    await assert.rejects(client.call('search/memory', {}, {}, { deadlineAt: Date.now() + 1000 }), { httpStatus: 429 });
    await assert.rejects(client.call('add/message', {}), { httpStatus: 429 });
    await assert.rejects(client.call('search/memory', {}, {}, { signal: abort.signal }), { httpStatus: 429 });
    assert.equal(calls, 3);
  });

  test('two active writes share admission across personal and project callers, independent of reads and uploads', async t => {
      const {client,config} = await setup(t);
      const personal = new PersonalCloud(config, undefined, client);
      t.after(() => {personal.close();client.close();});
      let release!: () => void;
      const gate = new Promise<void>(resolve => { release = resolve; });
      const post = t.mock.method(client.writes, 'post', async () => {
          await gate;
          return Response.json({code:0,data:{success:true,task_id:'ok'}});
      });
      const body = {messages:[{role:'user',content:'test'}], conversation_id:'session'};
      const first = client.call('add/message',body);
      const second = personal.execute('add',body);
      try {
          await t.waitFor(()=>assert.equal(post.mock.callCount(),2));
          const third = client.call('add/message',body,{}, {beforeSend:async()=>{throw Error('revoked');}});
          const denied = assert.rejects(third,/revoked/);
          assert.equal(client.writes.backlogged,true);
          t.mock.method(client.uploads,'post',async()=>Response.json({code:0,data:{success:true,task_id:'auto'}}));
          t.mock.method(client.searches,'post',async()=>Response.json({code:0,data:{memory_detail_list:[],project_detail_list:{topics:[],decisions:[],experiences:[],timelines:[],episodes:[],messages:[]}}}));
          await Promise.all([client.call('add/message',body,{batchId:'auto'}),client.call('search/memory',{})]);
          release();
          await denied;
          assert.equal(post.mock.callCount(),2);
      } finally {
          release();
          await Promise.all([first,second]);
      }
  });

  test('only background batches use the single upload socket and an uncertain write is never replayed', async t => {
    const f = await setup(t);
    t.after(() => f.client.close());
    const writes = t.mock.method(f.client.uploads, 'post');
    assert.equal(f.client.uploads.limit, 1);
    const body = { messages: [{role: 'user', content: 'test'}], conversation_id: 'session' };
    f.respond({success: true, task_id: 'manual'});
    await f.client.call('add/message', body);
    assert.equal(writes.mock.callCount(), 0);
    f.respond(null, 503, 503);
    await assert.rejects(f.client.call('add/message', body, {batchId: 'batch'}), {uncertain: true, httpStatus: 503});
    assert.equal(writes.mock.callCount(), 1);
    assert.equal(f.calls.length, 2);
    assert.deepEqual(f.calls[0]!.body, f.calls[1]!.body);
  });

  test('40305 leaves project and personal writes uncertain, including HTTP 429 responses', async t => {
    const f = await setup(t);
    const personal = new PersonalCloud(f.config);
    t.after(() => { f.client.close(); personal.close(); });
    const body = { messages: [{ role: 'user', content: 'test' }], conversation_id: 'session' };
    for (const status of [200, 429, 403]) {
      f.respond(null, 40305, status);
      await assert.rejects(f.client.call('add/message', body), { uncertain: true, businessCode: 40305 });
      const result = await personal.execute('add', body);
      assert.equal(result.status, 'UNCERTAIN');
      assert.match(result.error!.message, /40305/);
    }
    assert.equal(f.calls.length, 6);
  });

  test('project search reads all engineering hit groups and distinguishes empty from invalid responses', async t => {
    const f = await setup(t);
    const home = mkdtempSync(join(tmpdir(), 'pm-engineering-search-'));
    const service = new PluginService(home, {home, codexRoots: []});
    t.after(() => { service.close(); rmSync(home, {recursive: true, force: true}); });
    service.configure({baseUrl: f.config.value.baseUrl, authMode: 'none'});
    service.store.bindProject('Project', home, 'bound-space', service.config.value.baseUrl, 'copilot-cli');
    const session = service.store.registerSession({agentType: 'copilot-cli', cwd: home, nativeSessionId: 'host-session'});
    const turn = service.store.startTurn(session.id, 'turn');
    const search = () => service.search({sessionId: session.id, conversationId: turn.id, query: 'fixture'});
    const empty = {topics: [], decisions: [], experiences: [], timelines: [], episodes: [], messages: []};
    const hit = {id: 'stored-id', space_id: 'bound-space', content: 'topic text', relativity: 0.9};
    const all = {
      topics: [hit], decisions: [{...hit, content: 'decision text', topic_id: 'parent-topic',
        sources: [{conversation_id: 'source-chat', message_id: 'source-message'}, {conversation_id: 'another-source-chat', id: 'hidden-source-id'}],
        conflicts: [{content: 'conflicting text', create_time: '2026-12-09T10:00:00+08:00', user_ids: ['member-a'], id: 'hidden-conflict-id'}],
        history: [{content: 'hidden-history'}]}],
      experiences: [{...hit, content: 'experience text'}], timelines: [{...hit, content: 'timeline text'}], episodes: [{...hit, content: 'episode text'}],
      messages: [{conversation_id: 'returned-chat', message_id: 'returned-message', episode_id: 'returned-episode', content: 'message text', relativity: 0.8}],
    };
    f.respond({project_detail_list: all, text_mem: [{content: 'personal text'}]});
    const found = await search();
    assert.equal(found.status, 'FOUND');
    for (const value of ['topic text', 'decision text', 'experience text', 'timeline text', 'episode text', 'message text',
      'stored-id', 'bound-space', 'parent-topic', 'source-chat', 'another-source-chat', 'returned-chat', 'conflicting text', 'member-a'])
      assert.ok(found.data!.content.includes(value), value);
    for (const value of ['source-message', 'returned-message', 'returned-episode', 'hidden-source-id', 'hidden-conflict-id', 'hidden-history', 'personal text', 'relativity'])
      assert.ok(!found.data!.content.includes(value), value);
    assert.equal(f.calls[0].url, '/api/openmem/v1/search/memory');
    assert.deepEqual(f.calls[0].body.space_ids, ['bound-space']);
    f.respond({project_detail_list: empty});
    assert.equal((await search()).status, 'EMPTY');
    f.respond({project_detail_list: {...empty, messages: [{content: 9}, null, {content: '  '}]}});
    assert.equal((await search()).status, 'EMPTY');
    f.respond({project_detail_list: {...empty, messages: [{content: 'partial message', conversation_id: 'partial-chat'}]}});
    assert.match((await search()).data!.content, /partial-chat.*partial message/);
    for (const invalid of [{}, {topic_detail_list: []}, {project_detail_list: {topics: []}}, {project_detail_list: {...empty, topics: 'invalid'}}]) {
      f.respond(invalid);
      assert.equal((await search()).status, 'INVALID_RESPONSE');
    }
  });

  test('bound search requests personal and project views together and merges only public result fields', async t => {
    const f = await setup(t);
    const home = mkdtempSync(join(tmpdir(), 'pm-combined-search-'));
    const service = new PluginService(home, { home, codexRoots: [] });
    t.after(async () => { await service.stop(); rmSync(home, { recursive: true, force: true }); });
    service.configure({ baseUrl: f.config.value.baseUrl, authMode: 'none' });
    service.store.bindProject('Project', home, 'bound-space', service.config.value.baseUrl, 'copilot-cli');
    const source = { agentType: 'copilot-cli', cwd: home, nativeSessionId: 'combined-host', nativeTurnId: 'native-turn', event: 'turn-start' as const };
    const { createContext: context } = await service.createContext(source);
    const turn = await service.event(source);
    const empty = { topics: [], decisions: [], experiences: [], timelines: [], episodes: [], messages: [] };
    const personal = [{ memory_id: 'personal-id', id: 'ignored-id', memory: 'personal fact',
      space_id: 'hidden-space', conversation_id: 'hidden-chat', metadata: { secret: 'hidden-secret' } }];
    const project = { ...empty, decisions: [{ id: 'decision-id', space_id: 'bound-space', topic_id: 'topic-id',
      conversation_id: 'project-chat', content: 'project fact' }] };
    const personalContent = 'Memories (1)\n- [personal memory_id="personal-id"] personal fact';
    const projectContent = 'Decisions (1)\n- [decisions id="decision-id" space_id="bound-space" topic_id="topic-id" conversation_id="project-chat"] project fact';
    const cases = [
      { data: { memory_detail_list: personal, project_detail_list: project }, content: `个人记忆\n${personalContent}\n\n项目记忆\n${projectContent}` },
      { data: { memory_detail_list: personal, project_detail_list: empty }, content: `个人记忆\n${personalContent}` },
      { data: { memory_detail_list: [], project_detail_list: project }, content: `项目记忆\n${projectContent}` },
      { data: { memory_detail_list: [], project_detail_list: empty }, content: '' },
    ];
    for (const identity of [{ context }, { sessionId: turn.sessionId, conversationId: turn.conversationId! }]) {
      for (const item of cases) {
        f.respond(item.data);
        const before = f.calls.length;
        const result = await service.search({ ...identity, query: 'combined query' });
        assert.equal(result.status, item.content ? 'FOUND' : 'EMPTY', JSON.stringify(result));
        assert.equal(result.data!.content, item.content);
        assert.equal(f.calls.length, before + 1, 'both views use exactly one cloud request');
        assert.deepEqual(f.calls.at(-1)!.body, { user_id: 'memos-cli', query: 'combined query', space_ids: ['bound-space'],
          include_memory_view: ['detail_factual', 'preference', 'tool_memory', 'skill', 'profile', 'event', 'project'] });
        for (const hidden of ['ignored-id', 'hidden-space', 'hidden-chat', 'hidden-secret']) assert.ok(!result.data!.content.includes(hidden));
      }
      f.respond({ memory_detail_list: personal, project_detail_list: { topics: [] } });
      const malformed = await service.search({ ...identity, query: 'malformed combined response' });
      assert.equal(malformed.status, 'INVALID_RESPONSE', 'a malformed project response must not masquerade as complete personal results');
    }
  });
}

// cloud-retry
{
  function setup(t: TestContext) {
      const directory = mkdtempSync(join(tmpdir(), 'pm-cloud-retry-'));
      const config = new Configuration(directory);
      Object.assign(config.value, { baseUrl: 'https://fixture.invalid/', apiKey: 'fixture-secret' });
      t.after(() => rmSync(directory, { recursive: true, force: true }));
      return new CloudClient(config);
  }

  test('rate limiting exposes Retry-After seconds and HTTP dates without making upload uncertain', async t => {
      const client = setup(t);
      t.mock.timers.enable({ apis: ['Date'], now: new Date('2026-12-01T00:00:00Z') });
      let header = '23';
      t.mock.method(client.writes, 'post', async () => new Response('{"code":429}', { status: 429, headers: { 'Retry-After': header } }));
      const check = (delay: number | undefined) => assert.rejects(client.call('add/message', {}), (error: any) => {
          assert.equal(error.httpStatus, 429); assert.equal(error.uncertain, false); assert.equal(error.retryAfterMs, delay); return true;
      });
      await check(23000);
      header = new Date(Date.now() + 60000).toUTCString(); await check(60000);
      header = new Date(Date.now() - 60000).toUTCString(); await check(0);
      header = '999999999999999999999'; await check(7 * 24 * 60 * 60 * 1000);
      for (const value of ['invalid', '-3', '1.5', '']) { header = value; await check(undefined); }
  });
}

// cloud-message-ids
{
  const time = '2026-12-09T02:03:04.000Z';

  test('long cloud IDs are deterministic short projections and keep original source metadata intact', () => {
      const rows = ['first', 'second'].map(sourceId => ({ sourceId, nativeSessionId: 'session',
          raw: { timestamp: time }, message: { role: 'user', content: 'same text', chat_time: time } }));
      const projected: Message[] = filterUploadTraces(rows).map(row => row.message!);
      const original = structuredClone(projected);
      assert.ok(projected.every(message => String(message.id).length > 36));
      const wire = cloudMessages(projected);
      assert.ok(wire.every(message => /^pm_[0-9a-f]{32}$/.test(String(message.id))));
      assert.notEqual(wire[0]!.id, wire[1]!.id);
      assert.deepEqual(cloudMessages(projected), wire);
      assert.deepEqual(cloudMessages(wire), wire);
      assert.deepEqual(projected, original);
      assert.deepEqual(wire.map(message => message.chat_time), [time, time]);
      assert.equal(sourceMessageId(rows[0]!), projected[0]!.id);
  });

  test('a previously attempted upload with unknown acceptance cannot retry under a new wire ID', () => {
      const store = new Store(':memory:');
      try {
          const deliveries = new Deliveries(store), baseUrl = 'http://fixture';
          store.bindProject('Project', '/project', 'space', baseUrl, 'qwen-code');
          const session = store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/project' });
          store.startTurn(session.id, 'turn');
          const capturedAt = new Date(Date.now() + 1000).toISOString();
          store.capture(session.id, [{ sourceId: 'original-source', raw: { timestamp: capturedAt }, message: { role: 'user', content: 'confirmed fact', chat_time: capturedAt } }]);
          seedLegacyBatch(store, session.id, 'turn');
          const batch = store.batches()[0]!;
          store.db.prepare("UPDATE batches SET attempts=1 WHERE id=?").run(batch.id);
          store.db.prepare("INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,attempts,acceptanceUnknown,enqueuedAt,nextRunAt) VALUES(?,?,?,?,?,'pending',1,1,?,0)")
              .run(batch.id, baseUrl, batch.connectionId, 'space', 'live', Date.now());
          const before = JSON.stringify(store.batches()[0]!.messages);
          const delivery = store.row('SELECT * FROM batch_deliveries')!;
          assert.equal(deliveries.ready(delivery), undefined);
          assert.equal(store.row('SELECT status FROM batch_deliveries')!.status, 'blocked');
          assert.equal(JSON.stringify(store.batches()[0]!.messages), before);
      } finally { store.close(); }
  });
}

// engineering-tool-content
{
  const call = { id: 'fixture-call', type: 'function', function: { name: 'bash', arguments: '{"command":"pwd"}' } };
  const time = '2026-12-09T03:46:41.627Z';
  // Synthetic deduplicated batch shape for upload regression coverage.
  function failedBatch(): Message[] {
      return [
          { id: 'question', role: 'user', content: 'KEEP_QUESTION', chat_time: time },
          { id: 'reasoning', role: 'assistant', content: 'KEEP_REASONING', chat_time: time },
          { id: 'call', role: 'assistant', content: '', tool_calls: [structuredClone(call)], chat_time: time },
          { id: 'result', role: 'tool', content: 'KEEP_RESULT', tool_call_id: call.id, chat_time: time },
          { id: 'answer', role: 'assistant', content: 'KEEP_FINAL_REASONING\n\nKEEP_ANSWER', chat_time: time },
      ];
  }

  test('project and personal HTTP uploads both deliver tool calls with array content', async t => {
      const received: Record<string, any>[] = [];
      const server = createServer(async (req, res) => {
          let raw = ''; for await (const part of req) raw += part;
          received.push(JSON.parse(raw));
          res.writeHead(200, { 'Content-Type': 'application/json' });
          res.end(JSON.stringify({ code: 0, data: { success: true, task_id: 'receipt', status: 'running' } }));
      });
      server.listen(0, '127.0.0.1'); await once(server, 'listening');
      t.after(() => new Promise<void>(resolve => server.close(() => resolve())));
      const address = server.address(); assert.ok(address && typeof address !== 'string');
      const config = { value: { baseUrl: `http://127.0.0.1:${address.port}/api/openmem/v1`,
          apiKey: 'fixture-key', authMode: 'token' } } as Configuration;
      const project = new CloudClient(config), personal = new PersonalCloud(config);
      t.after(() => { project.close(); personal.close(); });
      const messages = failedBatch();
      messages[3]!.content = '';
      const before = structuredClone(messages);
      await project.call('add/message', messageRequest('user', { id: 'session', agentType: 'deepseek-harness' }, 'space', messages));
      assert.equal((await personal.execute('add', { messages, conversation_id: 'session', async_mode: true })).ok, true);
      assert.equal(received.length, 2);
      for (const body of received) {
          assert.deepEqual(body.messages, before.map((message, index) => {
              if (index === 2) return { ...message, content: [] };
              if (index === 3) return { ...message, content: [{ type: 'text', text: '**' }] };
              return message;
          }));
          assert.equal(body.async_mode, true);
      }
      assert.deepEqual(messages, before);
  });
}

test('SQLite write lock on cloud diagnostics preserves unknown upload acceptance', async t => {
  const { DatabaseSync } = await import('node:sqlite');
  const home = mkdtempSync(join(tmpdir(), 'pm-cloud-busy-'));
  const service = new PluginService(home);
  const writer = new DatabaseSync(join(home, 'memory.sqlite'));
  t.after(async () => { writer.close(); await service.stop(); rmSync(home, { recursive: true, force: true }); });
  service.configure({ apiKey: 'fixture' });
  let unavailable = false;
  t.mock.method(service.cloud.uploads, 'post', async () => {
    if (unavailable) return Response.json({ code: 50001 }, { status: 503, headers: { 'Retry-After': '2' } });
    throw new Error('synthetic network interruption');
  });
  const request = () => service.cloud.call('add/message', {
    user_id: 'fixture', space_ids: ['fixture'], messages: [{ role: 'user', content: 'fixture' }],
  }, { batchId: 'fixture' });
  await assert.rejects(request(), { kind: 'network', uncertain: true });
  writer.exec('BEGIN IMMEDIATE');
  await assert.rejects(request(), { kind: 'network', uncertain: true });
  unavailable = true;
  await assert.rejects(request(), { kind: 'http', uncertain: true, httpStatus: 503, businessCode: 50001, retryAfterMs: 2000 });
});

test('diagnostic fallback limits repeated errors and does not echo database error text', t => {
  const store = new Store(':memory:');
  t.after(() => store.close());
  store.db.exec("CREATE TEMP TRIGGER refuse_log BEFORE INSERT ON diagnostics BEGIN SELECT RAISE(ABORT, 'private-value'); END");
  const output: string[] = [];
  const write = t.mock.method(process.stderr, 'write', (line: string) => { output.push(line); return true; });
  store.diagnostic('sensitive-message');
  store.diagnostic('sensitive-message');
  write.mock.restore();
  assert.equal(output.length, 1);
  assert.doesNotMatch(output[0]!, /sensitive-message|private-value/);
  store.db.exec('DROP TRIGGER refuse_log');
  store.diagnostic('recovered');
  assert.equal(store.row('SELECT message FROM diagnostics')!.message, 'recovered');
  // A failed metadata lookup must not replace the upload error being reported.
  t.mock.method(store, 'session', () => { throw new Error('private-value'); });
  assert.doesNotThrow(() => store.uploads.report('acceptance_unknown', { sessionId: 'fixture' }));
});
