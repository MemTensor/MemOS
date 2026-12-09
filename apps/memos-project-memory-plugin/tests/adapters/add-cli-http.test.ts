import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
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
  const defaultEnv = {PATH: process.env.PATH, MEMOS_PM_URL: url, MEMOS_PM_DATA_DIR: home, COPILOT_AGENT_SESSION_ID: source.nativeSessionId};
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
  assert.deepEqual(f.writes[0]!.messages, [{role: 'user', content: `记忆修订\n原记忆 ID：memory::cube\n修订内容：${correction.content}\n修订原因：${correction.reason}`}]);

  f.responses.set('A', 400);
  const partial = await f.invoke(['--memory-id', 'memory::cube', '--input', '-'], JSON.stringify(correction), f.defaultEnv, 'correct');
  assert.equal(partial.code, 1);
  assert.equal(partial.value.status, 'PARTIAL');
  assert.ok(partial.value.data.deliveries.some((d: {taskId?: string}) => d.taskId === 'task-B'));
  assert.equal(f.writes.length, 3);
});

test('correct reuses personal add without bindings or host identity and reads JSON files', async t => {
  const f = await setup(t, []);
  const file = join(f.home, 'correction.json');
  await writeFile(file, JSON.stringify({content: '当前事实', reason: '用户提供的新依据'}));
  const args = ['--memory-id', 'original-id', '--input', file];
  for (const env of [f.defaultEnv, {PATH: process.env.PATH, MEMOS_PM_URL: f.url, MEMOS_PM_DATA_DIR: f.home}]) {
    const result = await f.invoke(args, undefined, env, 'correct');
    assert.equal(result.code, 0, JSON.stringify(result.value));
    assert.ok(JSON.stringify(result.value).includes('task-personal'));
  }
  assert.equal(f.writes.length, 2);
  for (const write of f.writes) {
    assert.equal(write.space_ids, undefined);
    assert.deepEqual(write.messages, [{role: 'user', content: '记忆修订\n原记忆 ID：original-id\n修订内容：当前事实\n修订原因：用户提供的新依据'}]);
  }
});

test('correct rejects malformed materials, unauthorized targets and expired host identity without uploading', async t => {
  const f = await setup(t);
  for (const input of ['{invalid', '{}', '[]', '{"content":"x"}', '{"content":" ","reason":"y"}', '{"content":"x","reason":1}', '{"content":"x","reason":"y","space_ids":["foreign"]}']) {
    const result = await f.invoke(['--memory-id', 'm', '--input', '-'], input, f.defaultEnv, 'correct');
    assert.equal(result.value.status, 'INVALID_INPUT');
  }
  const input = JSON.stringify({content: 'x', reason: 'y'});
  for (const args of [['--input', '-'], ['--memory-id', 'm', '--memory-id', 'n', '--input', '-']]) {
    const result = await f.invoke(args, input, f.defaultEnv, 'correct');
    assert.equal(result.value.status, 'INVALID_INPUT');
  }
  const foreign = await f.invoke(['--memory-id', 'm', '--input', '-', '--space-id', 'foreign'], input, f.defaultEnv, 'correct');
  assert.equal(foreign.value.status, 'NOT_BOUND');
  const stale = await f.invoke(['--memory-id', 'm', '--input', '-'], input, {...f.defaultEnv, MEMOS_PM_BIND_SESSION: 'invalid-json'}, 'correct');
  assert.equal(stale.value.status, 'CONTEXT_MISSING');
  assert.equal(f.writes.length, 0);
});

test('add text submits once to every bound Space and returns the actual per-Space task IDs', async t => {
  const f = await setup(t);
  f.service.store.bindProject('fixture', f.home, 'other-agent', f.service.config.value.baseUrl, 'qwen-code');
  const text = "保留 'quotes'、换行\n与 $HOME。";
  const {code, value} = await f.invoke([text]);
  assert.equal(value.status, 'ACCEPTED', JSON.stringify(value));
  assert.equal(code, 0);
  assert.deepEqual(value.data.deliveries.map((d: {spaceId: string; taskId: string; status: string}) => [d.spaceId, d.taskId, d.status]).sort(),
    [['A', 'task-A', 'accepted'], ['B', 'task-B', 'accepted']]);
  assert.deepEqual(f.writes.map(write => write.space_ids).sort(), [['A'], ['B']]);
  for (const write of f.writes) {
    assert.deepEqual(write.messages, [{role: 'user', content: text}]);
    assert.deepEqual(write.allow_memory_view, ['project']);
    assert.equal(write.agent_id, f.source.agentType);
    assert.equal(write.user_id, f.service.config.value.userId);
    assert.ok(write.conversation_id);
  }
});

test('add reads structured JSON from file or stdin and restricts explicit writes to one bound Space', async t => {
  const f = await setup(t);
  const input = {messages: [{role: 'user', content: '原始材料', id: 'source-id'}], conclusions: ['确认一', '确认二']};
  const file = join(f.home, 'materials.json');
  await writeFile(file, JSON.stringify(input));
  const fileResult = await f.invoke(['--space-id', 'B', '--input', file]);
  assert.equal(fileResult.code, 0, JSON.stringify(fileResult.value));
  const stdinResult = await f.invoke(['--input', '-', '--space-id', 'B'], JSON.stringify(input));
  assert.equal(stdinResult.code, 0, JSON.stringify(stdinResult.value));
  assert.deepEqual(f.writes.map(write => write.space_ids), [['B'], ['B']]);
  for (const write of f.writes) assert.deepEqual(write.messages, [...input.messages, ...input.conclusions.map(content => ({role: 'user', content}))]);
});

test('add rejects unauthorized targets, invalid input and stale identity before submitting', async t => {
  const f = await setup(t);
  f.service.store.bindProject('separate', join(f.home, 'elsewhere'), 'foreign', f.service.config.value.baseUrl, f.source.agentType);
  for (const args of [['hello', '--space-id', 'foreign'], ['hello', '--space-id', 'unknown']]) {
    const result = await f.invoke(args);
    assert.equal(result.code, 1);
    assert.equal(result.value.status, 'NOT_BOUND');
  }
  for (const [args, stdin] of [
    [['hello', '--input', '-'], '{}'], [['--input', '-'], '{invalid'], [['--input', '-'], '{"messages":[]}'],
    [['--input', '-'], '{"conclusions":["fixture"],"space_ids":["foreign"]}'],
  ] as const) {
    const result = await f.invoke([...args], stdin);
    assert.equal(result.code, 1);
    assert.equal(result.value.status, 'INVALID_INPUT');
  }
  await f.service.createContext({...f.source, event: 'turn-end'});
  const expired = await f.invoke(['stale content'], undefined, {...f.defaultEnv, COPILOT_AGENT_SESSION_ID: '', MEMOS_PM_BIND_CONTEXT: f.token});
  assert.equal(expired.value.status, 'CONTEXT_MISSING');
  assert.equal(f.writes.length, 0);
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
