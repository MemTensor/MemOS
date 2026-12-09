import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../helpers/configured-service.ts';

test('project search and upload acceptance use engineering fields and keep local turn validation', async t => {
  const directory = mkdtempSync(join(tmpdir(), 'pm-engineering-service-'));
  const calls: { path: string; body: Record<string, any> }[] = [];
  const cloud = createServer(async (req, res) => {
    let raw = ''; for await (const part of req) raw += part;
    const path = req.url!, body = JSON.parse(raw || '{}'); calls.push({ path, body });
    const data = path === '/search/memory' ? { project_detail_list: {
      topics: [], decisions: [{ content: 'Engineering decision', space_id: 'space' }], experiences: [], timelines: [], episodes: [], messages: [],
    } } : path === '/add/message' ? { success: true, task_id: 'pm-task', status: 'running' }
      : path === '/get/status' ? { task_id: 'pm-task', status: 'completed', memory_views: { project: { memory_ids: [], } } }
      : { topic_detail_list: [] };
    res.setHeader('Content-Type', 'application/json'); res.end(JSON.stringify({ code: 0, data }));
  });
  cloud.listen(0, '127.0.0.1'); await once(cloud, 'listening');
  const address = cloud.address(); assert.ok(address && typeof address !== 'string');
  const service = new PluginService(directory, { home: directory, codexRoots: [] });
  service.configure({ baseUrl: `http://127.0.0.1:${address.port}`, apiKey: 'fixture-key' });
  t.after(async () => {
    await service.stop(); await new Promise<void>(resolve => cloud.close(() => resolve()));
    rmSync(directory, { recursive: true, force: true });
  });
  service.store.bindProject('Project', directory, 'space', service.config.value.baseUrl, 'qwen-code');
  const identity = { agentType: 'qwen-code', cwd: directory, nativeSessionId: 'native', turnKey: 'first' };
  const sourceTime = new Date().toISOString();
  const turn = await service.event({ ...identity, event: 'turn-start', records: [
    { sourceId: 'question', raw: { role: 'user', content: 'fixture question', timestamp: sourceTime } },
  ] });
  const search = await service.search({ sessionId: turn.sessionId, conversationId: turn.conversationId!, query: 'question' });
  assert.equal(search.status, 'FOUND', JSON.stringify(search));
  assert.match(search.data!.content, /Engineering decision/);
  assert.deepEqual(calls.find(call => call.path === '/search/memory')!.body,
    { user_id: 'memos-cli', query: 'question', space_ids: ['space'], include_memory_view: ['detail_factual', 'preference', 'tool_memory', 'skill', 'profile', 'event', 'project'] });
  const beforeInvalid = calls.length;
  assert.equal((await service.search({ sessionId: turn.sessionId, conversationId: 'expired', query: 'question' })).status, 'CONTEXT_MISSING');
  assert.equal(calls.length, beforeInvalid);
  await service.event({ ...identity, event: 'turn-end', records: [
    { sourceId: 'answer', raw: { role: 'assistant', content: 'fixture answer', timestamp: sourceTime } },
  ] });
  await service.sync();
  assert.equal(calls.some(call => call.path === '/get/status'), false);
  assert.equal(service.store.row('SELECT taskId FROM batch_deliveries')?.taskId, 'pm-task');
  const upload = calls.find(call => call.path === '/add/message')!;
  assert.ok(upload.body.messages.every((message: any) => message.id.length <= 36));
  assert.deepEqual(upload.body.messages.map((message: any) => message.chat_time), [sourceTime, sourceTime]);
});
