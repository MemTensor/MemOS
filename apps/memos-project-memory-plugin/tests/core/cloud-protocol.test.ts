import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Configuration } from '../../src/config/config.ts';
import { CloudClient, type CloudFailure } from '../../src/cloud/client.ts';
import { PluginService } from '../helpers/configured-service.ts';
import { requestBodyBytes, prepareRequest } from '../../src/cloud/protocol.ts';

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

test('engineering protocol keeps POST, zero success code, Token and canonical fields', async t => {
  const f = await setup(t); f.respond({ success: true, task_id: 'task', status: 'running' });
  const input = { user_id: 'user', conversation_id: 'session', async_mode: true, messages: [{ id: 'message', role: 'user', content: 'hello' }] };
  await f.client.call('add/message', input); assert.equal(f.calls[0]!.url, '/api/openmem/v1/add/message'); assert.deepEqual(f.calls[0]!.body, input); assert.equal(f.calls[0]!.headers.authorization, 'Token fixture-secret');
  assert.equal(requestBodyBytes(input), Buffer.byteLength(JSON.stringify(f.calls[0]!.body)));
  assert.throws(() => prepareRequest(f.config.value, 'scheduler/status', {}), /未知云服务操作/);
  f.respond({ status: 'completed' }); await f.client.call('get/status', { task_id: 'task' }); assert.equal(f.calls[1]!.method, 'POST');
  assert.equal(f.calls[1]!.url, '/api/openmem/v1/get/status');
  assert.deepEqual(f.calls[1]!.body, { task_id: 'task' });
  f.respond({ space_id: 'space' }, 200); await assert.rejects(f.client.call('create/space', { space_name: 'wrong envelope' }), /200/);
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
    assert.equal((await search()).status, 'UNAVAILABLE');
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
  const personalContent = '- [personal memory_id="personal-id"] personal fact';
  const projectContent = '- [decisions id="decision-id" space_id="bound-space" topic_id="topic-id" conversation_id="project-chat"] project fact';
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
    assert.equal(malformed.status, 'UNAVAILABLE', 'a malformed project response must not masquerade as complete personal results');
  }
});

test('engineering create sends only space_name, and overview keeps the topic list contract', async t => {
  const f = await setup(t);
  f.respond({space_id: 'created'});
  await f.client.call('create/space', {space_name: 'Project', domains: [{domain: 'Engineering'}]});
  assert.deepEqual(f.calls[0].body, {space_name: 'Project'});
  const overview = {topic_detail_list: [{topic_summary: 'Project summary'}]};
  f.respond(overview);
  assert.deepEqual(await f.client.call('get/memory', {space_id: 'created'}), overview);
  f.respond({project_detail_list: {}});
  await assert.rejects(f.client.call('get/memory', {space_id: 'created'}), /主题列表/);
});
