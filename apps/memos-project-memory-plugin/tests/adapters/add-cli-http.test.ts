import test from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import { once } from 'node:events';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { createServer, type Server } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { PluginService } from '../../src/server/service.ts';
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
  const local = createLocalServer(service);
  const url = await listen(local);
  t.after(async () => {
    await Promise.all([local, cloud].map(server => new Promise<void>(resolve => server.close(() => resolve()))));
    service.close();
    await rm(home, {recursive: true, force: true});
  });
  const source = {agentType: 'copilot-cli', nativeSessionId: 'current-session', nativeTurnId: 'current-turn', cwd: home, event: 'turn-start' as const};
  service.configure({baseUrl: cloudUrl, personalBaseUrl: cloudUrl, apiKey: 'fixture-key', apiMode: 'engineering', authMode: 'none'});
  for (const id of targets) service.store.bindProject('fixture', home, id, cloudUrl, source.agentType);
  const token = (await service.createContext(source)).createContext;
  await service.event(source);
  const defaultEnv = {PATH: process.env.PATH, MEMOS_PM_URL: url, MEMOS_PM_DATA_DIR: home, COPILOT_AGENT_SESSION_ID: source.nativeSessionId};
  async function invoke(args: string[], stdin?: string, env: NodeJS.ProcessEnv = defaultEnv) {
    const proc = spawn(process.execPath, [cli, 'add', ...args], {env, cwd: home, stdio: ['pipe', 'pipe', 'pipe']});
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
