import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { createServer, type Server } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { PluginService, configureAgent } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

const cli = fileURLToPath(new URL('../../src/cli/index.ts', import.meta.url));

async function listen(server: Server) {
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  const address = server.address();
  assert.ok(address && typeof address !== 'string');
  return `http://127.0.0.1:${address.port}`;
}

async function setup(t: test.TestContext, targets = ['A', 'B']) {
  const home = await mkdtemp(join(tmpdir(), 'pm-add-cli-'));
  const writes: Array<{space_ids: string[]; user_id: string; agent_id: string; conversation_id: string; allow_memory_view: string[]; messages: unknown[]}> = [];
  const responses = new Map<string, number>();
  const cloud = createServer(async (req, res) => {
    res.setHeader('Content-Type', 'application/json');
    if (req.url !== '/add/message' || req.method !== 'POST') { res.writeHead(404); res.end('{}'); return; }
    let text = '';
    for await (const chunk of req) text += chunk;
    const body = JSON.parse(text);
    writes.push(body);
    const target = body.space_ids?.[0] ?? 'personal';
    const status = responses.get(target) ?? 200;
    res.writeHead(status);
    res.end(JSON.stringify(status === 200 ? {code: 0, data: {success: true, task_id: 'task-' + target, status: 'running'}} : {code: status, message: 'mock rejection'}));
  });
  const cloudUrl = await listen(cloud);
  const service = new PluginService(home, {home, codexRoots: []});
  configureAgent(home, 'copilot-cli');
  t.mock.method(service['automaticSpace'], 'ensure', async () => {});
  const local = createLocalServer(service);
  const url = await listen(local);
  t.after(async () => {
    await Promise.all([local, cloud].map(server => new Promise<void>(resolve => server.close(() => resolve()))));
    service.close();
    await rm(home, {recursive: true, force: true});
  });
  const source = {agentType: 'copilot-cli', nativeSessionId: 'current-session', nativeTurnId: 'current-turn', cwd: home, event: 'turn-start' as const};
  service.configure({baseUrl: cloudUrl, apiKey: 'fixture-key', authMode: 'none'});
  for (const id of targets) service.store.bindProject('fixture', home, id, cloudUrl, source.agentType);
  const token = (await service.createContext(source)).createContext;
  await service.event(source);
  const defaultEnv = {PATH: process.env.PATH, MEMOS_PM_URL: url, MEMOS_PM_DATA_DIR: home,
    COPILOT_AGENT_SESSION_ID: source.nativeSessionId, MEMOS_PM_BIND_CONTEXT: token};
  async function invoke(args: string[], stdin?: string, env: NodeJS.ProcessEnv = defaultEnv, command = 'add') {
    const proc = spawn(process.execPath, [cli, command, ...args], {env, cwd: home, stdio: ['pipe', 'pipe', 'pipe']});
    let stdout = '', stderr = '';
    proc.stdout.on('data', chunk => stdout += chunk);
    proc.stderr.on('data', chunk => stderr += chunk);
    proc.stdin.end(stdin);
    const [code] = await once(proc, 'close');
    assert.ok(stdout.trim(), stderr);
    return {code, value: JSON.parse(stdout)};
  }
  return {home, url, token, service, source, defaultEnv, writes, responses, invoke};
}

test('correct wraps the original ID, correction and reason in a user message and uses bound add deliveries', async t => {
  const f = await setup(t);
  const correction = {content: "规则改为 '400 不重试'\n保留 $HOME 原文", reason: '依据：已核对测试结果'};
  const result = await f.invoke(['--memory-id', 'memory::cube', '--input', '-', '--space-id', 'B'], JSON.stringify(correction), f.defaultEnv, 'correct');
  assert.equal(result.code, 0, JSON.stringify(result.value));
  assert.equal(result.value.status, 'ACCEPTED');
  assert.deepEqual(result.value.data.deliveries, [{spaceId: 'B', status: 'accepted', taskId: 'task-B'}]);
  assert.equal(f.writes.length, 1);
  assert.deepEqual(f.writes[0]!.space_ids, ['B']);
  assert.deepEqual(f.writes[0]!.messages, [{role: 'user', content: `Memory correction\nOriginal memory ID: memory::cube\nCorrection: ${correction.content}\nReason: ${correction.reason}`}]);

  f.responses.set('A', 400);
  const partial = await f.invoke(['--memory-id', 'memory::cube', '--input', '-'], JSON.stringify(correction), f.defaultEnv, 'correct');
  assert.equal(partial.code, 1);
  assert.equal(partial.value.status, 'PARTIAL');
  assert.ok(partial.value.data.deliveries.some((d: {taskId?: string}) => d.taskId === 'task-B'));
  assert.equal(f.writes.length, 3);
});

test('add with no bindings uses personal memory and partial project delivery retains accepted task IDs', async t => {
  const empty = await setup(t, []);
  const personal = await empty.invoke(['fixture']);
  assert.equal(personal.value.status, 'ACCEPTED');
  assert.equal(personal.value.data.scope, 'personal');
  assert.equal(personal.value.data.taskId, 'task-personal');
  assert.equal(empty.writes.length, 1);
  assert.equal(empty.writes[0]!.space_ids, undefined);

  const f = await setup(t);
  f.responses.set('A', 400);
  const {code, value} = await f.invoke(['fixture']);
  assert.equal(code, 1);
  assert.equal(value.status, 'PARTIAL', JSON.stringify(value));
  assert.deepEqual(f.writes.map(write => write.space_ids).sort(), [['A'], ['B']]);
  assert.ok(value.data.deliveries.some((d: {spaceId: string; status: string; taskId?: string}) => d.spaceId === 'A' && d.status === 'failed' && !d.taskId));
  assert.ok(value.data.deliveries.some((d: {spaceId: string; status: string; taskId: string}) => d.spaceId === 'B' && d.status === 'accepted' && d.taskId === 'task-B'));
});

test('an unconfirmed add response retains its target without claiming acceptance or retrying', async t => {
  const f = await setup(t, ['A']);
  f.responses.set('A', 503);
  const {code, value} = await f.invoke(['fixture']);
  assert.equal(code, 1);
  assert.equal(value.status, 'UNCERTAIN');
  assert.deepEqual(value.data.deliveries.map((d: {spaceId: string; status: string; taskId?: string}) => [d.spaceId, d.status, d.taskId]), [['A', 'uncertain', undefined]]);
  assert.deepEqual(f.writes.map(write => write.space_ids), [['A']]);
});
