import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Configuration } from '../../src/config/config.ts';
import { CloudClient, type CloudFailure } from '../../src/cloud/client.ts';
import { PluginService } from '../../src/server/service.ts';
import { requestBodyBytes } from '../../src/cloud/protocol.ts';

async function setup(t: TestContext, mode: 'algorithm' | 'engineering' = 'algorithm') {
  const directory = mkdtempSync(join(tmpdir(), 'pm-protocol-'));
  const calls: { url: string; method: string; headers: Record<string, unknown>; body: any }[] = [];
  let response: { status: number; body: unknown } = { status: 200, body: { code: mode === 'algorithm' ? 200 : 0, data: {} } };
  const server = createServer(async (req, res) => {
    let raw = ''; for await (const part of req) raw += part;
    calls.push({ url: req.url!, method: req.method!, headers: req.headers, body: raw ? JSON.parse(raw) : undefined });
    res.writeHead(response.status, { 'Content-Type': 'application/json' }); res.end(JSON.stringify(response.body));
  });
  server.listen(0, '127.0.0.1'); await once(server, 'listening');
  const address = server.address(); assert.ok(address && typeof address !== 'string');
  const config = new Configuration(directory);
  config.update({ apiMode: mode, baseUrl: `http://127.0.0.1:${address.port}/custom/product/`, authMode: mode === 'algorithm' ? 'none' : 'token', cloudProjectId: 'tenant-fixture', apiKey: mode === 'algorithm' ? '' : 'fixture-secret' });
  const failures: CloudFailure[] = [], client = new CloudClient(config, failure => failures.push(failure));
  t.after(async () => { await new Promise<void>(resolve => server.close(() => resolve())); rmSync(directory, { recursive: true, force: true }); });
  return { calls, config, client, failures, respond(data: unknown, code = mode === 'algorithm' ? 200 : 0, status = 200, extra = {}) { response = { status, body: { code, data, ...extra } }; } };
}

test('algorithm upload maps session, async mode and message IDs and selects project receipt rather than first array item', async t => {
  const f = await setup(t);
  f.config.update({ apiMode: 'algorithm', apiKey: 'fixture-secret' });
  f.respond([{ memory_view: 'text', success: true, task_id: 'other' }, { memory_view: 'project', success: true, task_id: 'project-task', status: 'running' }]);
  const input = { user_id: 'member', conversation_id: 'session', agent_id: 'agent', space_ids: ['space'], allow_memory_view: ['project'], async_mode: true,
    messages: [{ id: 'user-msg', role: 'user', content: 'hello', chat_time: '2026-11-23T10:00:00Z' }, { id: 'tool', role: 'tool', tool_call_id: 'call', content: '{"domain":"keep","id":"business-id"}' }] };
  const result = await f.client.call<{ task_id: string }>('add/message', input);
  assert.equal(result.task_id, 'project-task'); assert.equal(f.calls[0]!.url, '/custom/product/add');
  const body = f.calls[0]!.body; assert.equal(body.session_id, 'session'); assert.equal(body.conversation_id, undefined); assert.equal(body.async_mode, 'async'); assert.equal(body.project_id, 'tenant-fixture');
  assert.equal(f.calls[0]!.headers.authorization, 'Token fixture-secret');
  assert.equal(requestBodyBytes(f.config.value, input), Buffer.byteLength(JSON.stringify(body), 'utf8'));
  assert.equal(body.messages[0].message_id, 'user-msg'); assert.equal(body.messages[0].id, undefined);
  assert.equal(body.messages[1].tool_call_id, 'call'); assert.equal(body.messages[1].content, input.messages[1]!.content);
  assert.equal(input.messages[0]!.id, 'user-msg');
});

test('engineering protocol keeps POST, zero success code, Token and canonical fields', async t => {
  const f = await setup(t, 'engineering'); f.respond({ success: true, task_id: 'task', status: 'running' });
  const input = { user_id: 'user', conversation_id: 'session', async_mode: true, messages: [{ id: 'message', role: 'user', content: 'hello' }] };
  await f.client.call('add/message', input); assert.equal(f.calls[0]!.url, '/custom/product/add/message'); assert.deepEqual(f.calls[0]!.body, input); assert.equal(f.calls[0]!.headers.authorization, 'Token fixture-secret');
  f.respond({ status: 'completed' }); await f.client.call('get/status', { task_id: 'task' }); assert.equal(f.calls[1]!.method, 'POST');
  f.respond({ space_id: 'space' }, 200); await assert.rejects(f.client.call('create/space', { space_name: 'wrong envelope' }), /200/);
});


test('project search reads all algorithm hit groups and distinguishes empty from invalid responses', async t => {
  const f = await setup(t);
  const home = mkdtempSync(join(tmpdir(), 'pm-algorithm-search-'));
  const service = new PluginService(home, {home, codexRoots: []});
  t.after(() => { service.close(); rmSync(home, {recursive: true, force: true}); });
  service.configure({baseUrl: f.config.value.baseUrl, apiMode: 'algorithm', authMode: 'none'});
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
  f.respond({project_mem: all, text_mem: [{content: 'personal text'}]});
  const found = await search();
  assert.equal(found.status, 'FOUND');
  for (const value of ['topic text', 'decision text', 'experience text', 'timeline text', 'episode text', 'message text',
    'stored-id', 'bound-space', 'parent-topic', 'source-chat', 'another-source-chat', 'returned-chat', 'conflicting text', 'member-a'])
    assert.ok(found.data!.content.includes(value), value);
  for (const value of ['source-message', 'returned-message', 'returned-episode', 'hidden-source-id', 'hidden-conflict-id', 'hidden-history', 'personal text', 'relativity'])
    assert.ok(!found.data!.content.includes(value), value);
  assert.equal(f.calls[0].url, '/custom/product/search');
  assert.deepEqual(f.calls[0].body.space_ids, ['bound-space']);
  f.respond({project_mem: empty});
  assert.equal((await search()).status, 'EMPTY');
  f.respond({project_mem: {...empty, messages: [{content: 9}, null, {content: '  '}]}});
  assert.equal((await search()).status, 'EMPTY');
  f.respond({project_mem: {...empty, messages: [{content: 'partial message', conversation_id: 'partial-chat'}]}});
  assert.match((await search()).data!.content, /partial-chat.*partial message/);
  for (const invalid of [{}, {topic_detail_list: []}, {project_mem: {topics: []}}, {project_mem: {...empty, topics: 'invalid'}}]) {
    f.respond(invalid);
    assert.equal((await search()).status, 'UNAVAILABLE');
  }
});

test('engineering search applies the same field whitelist while keeping summary and description text', async t => {
  const f = await setup(t, 'engineering');
  f.respond({topic_detail_list: [
    {id: 'topic-id', space_id: 'space-id', topic_id: 'parent-topic', conversation_id: 'direct-chat',
      topic_summary: 'Summary', topic_description: 'Description\ncontinued', sources: [{conversation_id: 'source-chat', message_id: 'hidden-message'}],
      domain: 'hidden-domain', history: [{content: 'hidden-history'}], metadata: {secret: 'hidden-metadata'},
      conflicts: [{content: 'hidden-topic-conflict'}]},
    {content: 'Direct content', message_id: 'hidden-direct-message'},
    {topic_description: 'Partial topic', id: null, space_id: 42},
    {topic_summary: '  ', topic_description: null},
  ], memory_detail_list: [{memory: 'hidden-personal'}]});
  const result = await f.client.call<{content: string}>('search/memory', {space_ids: ['space-id'], query: 'fixture'});
  assert.equal(result.content, '- [topics id="topic-id" space_id="space-id" topic_id="parent-topic" conversation_id="direct-chat"] Summary\n  Description\n  continued'
    + '\n  来源 conversation_id="source-chat"\n\n- [topics] Direct content\n\n- [topics] Partial topic');
  f.respond({topic_detail_list: [{id: 'empty-id', content: 7}]});
  assert.equal((await f.client.call<{content: string}>('search/memory', {query: 'fixture'})).content, '');
  f.respond({topic_detail_list: {}});
  await assert.rejects(f.client.call('search/memory', {query: 'fixture'}), /主题列表/);
});

test('algorithm create_space sends only its supported business fields, and overview keeps the topic list contract', async t => {
  const f = await setup(t);
  f.respond({space_id: 'created'});
  await f.client.call('create/space', {space_name: 'Project', domains: [{domain: 'Engineering'}]});
  assert.deepEqual(f.calls[0].body, {space_name: 'Project', project_id: 'tenant-fixture'});
  const engineering = await setup(t, 'engineering');
  engineering.respond({space_id: 'created'});
  const create = {space_name: 'Project', domains: [{domain: 'Engineering'}]};
  await engineering.client.call('create/space', create);
  assert.deepEqual(engineering.calls[0].body, create);
  const overview = {topic_detail_list: [{topic_summary: 'Project summary'}]};
  f.respond(overview);
  assert.deepEqual(await f.client.call('get/memory', {space_id: 'created'}), overview);
  f.respond({project_mem: {}});
  await assert.rejects(f.client.call('get/memory', {space_id: 'created'}), /主题列表/);
});
