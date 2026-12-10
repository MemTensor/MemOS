import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../../helpers/configured-service.ts';
import { run, type Request } from '../../../src/cli/run.ts';
import { captureUploads } from '../../helpers/capture-uploads.ts';

async function fixture(t: { after(fn: () => Promise<void>): void }) {
  const home = await mkdtemp(join(tmpdir(), 'pm-prime-capture-'));
  const { uploads, call } = captureUploads();
  let service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
  t.after(async () => { service.close(); await rm(home, { recursive: true, force: true }); });
  service.cloud.call = call;
  service.configure({ authMode: 'none' });
  const cwd = join(home, 'project'), root = join(home, '.prime/agent/sessions'), path = join(root, 'native.jsonl');
  await mkdir(root, { recursive: true });
  await mkdir(join(home, '.memos-project-memory/adapters'), { recursive: true });
  await writeFile(join(home, '.memos-project-memory/adapters/prime-agent.json'), JSON.stringify({ installed: true }));
  service.store.bindProject('project', cwd, 'space', service.config.value.baseUrl, 'prime-agent');
  let time = Date.now() + 10, seq = 0;
  const rows: Record<string, unknown>[] = [{ type: 'session', id: 'native', cwd, rlmDepth: 0 }];
  const status = { sessionId: 'native', sessionFile: path, cwd, activity: 'idle', isStreaming: false, isCompacting: false, isSessionActive: false, unfinishedActionCount: 0, sessionActions: { queuedCount: 0, steering: [], followUps: [] } };
  const connect = () => { service.prime.readStatus = async () => [status]; }; connect();
  const add = (message: Record<string, unknown>) => {
    const row = { type: 'message', id: `entry-${++seq}`, parentId: rows.length === 1 ? null : rows.at(-1)!.id,
      timestamp: new Date(++time).toISOString(), message }; rows.push(row); return row;
  };
  const save = () => writeFile(path, rows.map(row => JSON.stringify(row)).join('\n') + '\n');
  return { rows, status, root, add, save, get service() { return service; },
    restart() { service.close(); service = new PluginService(join(home, 'data'), { home, codexRoots: [] }); service.cloud.call = call; connect(); },
    uploads };
}

test('Prime native terminal conversation uploads full tool trace once after idle; replay/restart deduplicate', async t => {
  const f = await fixture(t);
  f.add({ role: 'user', content: [{ type: 'text', text: 'check project' }] });
  f.add({ role: 'assistant', content: [{ type: 'thinking', thinking: 'inspect it' }, { type: 'toolCall', id: 'call', name: 'python_repl', arguments: { code: 'print(1)' } }], stopReason: 'toolUse' });
  await f.save(); await f.service.sync(); assert.equal(f.uploads.length, 0);
  f.add({ role: 'toolResult', toolCallId: 'call', toolName: 'python_repl', content: [{ type: 'text', text: '1' }] });
  f.add({ role: 'assistant', content: [{ type: 'text', text: 'done' }], stopReason: 'stop' });
  f.status.isStreaming = true;
  await f.save(); await f.service.sync(); assert.equal(f.uploads.length, 0);
  f.status.isStreaming = false;
  await f.service.sync(); assert.equal(f.uploads.length, 1);
  assert.deepEqual(f.uploads[0]?.space_ids, ['space']);
  const messages = f.uploads[0]!.messages;
  assert.deepEqual(messages.map((m: { role: string }) => m.role), ['user', 'assistant', 'assistant', 'tool', 'assistant']);
  assert.equal(messages[1]!.content, 'inspect it');
  assert.deepEqual(messages[2]!.tool_calls, [{ id: 'call', type: 'function', function: { name: 'python_repl', arguments: '{"code":"print(1)"}' } }]);
  assert.equal(messages[3]!.tool_call_id, 'call');
  assert.deepEqual(JSON.parse(String(messages[3]!.content)), [{ type: 'text', text: '1' }]);
  assert.equal(messages[4]!.content, 'done');
  assert.deepEqual(messages.map(m => m.id), ['entry-1', 'entry-2:part:0', 'entry-2:part:1', 'entry-3', 'entry-4']);
  const sourceTimes = f.rows.filter(row => row.type === 'message').map(row => row.timestamp);
  assert.deepEqual(messages.map(m => m.chat_time), [sourceTimes[0], sourceTimes[1], sourceTimes[1], sourceTimes[2], sourceTimes[3]]);
  assert.equal(f.service.store.rows('SELECT * FROM projects').length, 1);
  await f.service.sync(); f.restart(); await f.service.sync(); assert.equal(f.uploads.length, 1);
});

test('the unified CLI derives Prime search and space creation identity from its native session', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'pm-prime-cli-'));
  t.after(() => rm(dir, {recursive: true, force: true}));
  const native = 'prime-cli';
  const user = {type: 'message', id: 'user-turn', parentId: null, timestamp: '2026-01-01T00:00:00Z', message: {role: 'user', content: [{type: 'text', text: 'query'}]}};
  await writeFile(join(dir, native + '.jsonl'), [{type: 'session', id: native, cwd: dir, rlmDepth: 0}, user].map(row => JSON.stringify(row)).join('\n') + '\n');
  const requests: Array<{path: string; body: unknown}> = [];
  const request: Request = async <T>(path: string, body: unknown) => {
    requests.push({path, body});
    switch (path) {
      case '/api/events': return {sessionId: 's', conversationId: 't', overview: ''} as T;
      case '/api/search': return {ok: true, status: 'FOUND', data: {content: 'fact'}} as T;
      case '/api/create-context': return {createContext: 'c'} as T;
      case '/api/bind-context': return {context: 'c'} as T;
      case '/api/create': return {ok: true, status: 'CREATED'} as T;
      default: throw new Error('Unexpected request ' + path);
    }
  };
  const env = {RLM_SESSION_ID: native, PRIME_AGENT_SESSION_DIR: dir};
  assert.equal((await run(['search', 'question'], request, env)).status, 'FOUND');
  assert.equal((await run(['space', 'create', '--name', 'name', '--domain', 'domain'], request, env)).status, 'CREATED');
  assert.deepEqual(requests.map(row => row.path), ['/api/events', '/api/bind-context', '/api/search', '/api/create-context', '/api/create']);
  assert.deepEqual(requests[1]!.body, {agentType: 'prime-agent', nativeSessionId: native, nativeTurnId: user.id});
  assert.deepEqual(requests[2]!.body, {context: 'c', query: 'question'});
  assert.deepEqual(requests[4]!.body, {context: 'c', name: 'name', domain: 'domain'});
});

test('Prime search uses the exact token already established by native capture', async t => {
  const f = await fixture(t);
  const user = f.add({role: 'user', content: 'original question'}); await f.save();
  f.service.cloud.call = async endpoint => {
    assert.equal(endpoint, 'search/memory');
    return {content: 'PERSONAL\nPROJECT'} as any;
  };
  const requests: Array<{path: string; body: any}> = [];
  const request: Request = async <T>(path: string, body: any) => {
    requests.push({path, body});
    if(path === '/api/events')return await f.service.event(body) as T;
    if(path === '/api/bind-context')return await f.service.bindContext(body) as T;
    if(path === '/api/search')return await f.service.search(body) as T;
    throw new Error('Unexpected route: ' + path);
  };
  const result = await run(['search', 'original question'], request, {RLM_SESSION_ID: 'native', PRIME_AGENT_SESSION_DIR: f.root});
  assert.equal(result.status, 'FOUND');
  assert.deepEqual(requests.map(call => call.path), ['/api/events', '/api/bind-context', '/api/search']);
  assert.equal(requests[1]!.body.nativeTurnId, user.id);
  const stored = f.service.store.row('SELECT token FROM create_contexts WHERE nativeTurnId=?', String(user.id));
  assert.equal(requests[2]!.body.context, stored?.token);
  assert.equal(f.service.store.rows('SELECT token FROM create_contexts').length, 1);
});

test('Prime search never rereads a newer native user to replace its originating turn', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'pm-prime-turn-switch-'));
  t.after(() => rm(dir, {recursive: true, force: true}));
  const native = 'prime-cli', path = join(dir, native + '.jsonl');
  const user = {type: 'message', id: 'old-user', parentId: null, timestamp: new Date().toISOString(), message: {role: 'user', content: 'old question'}};
  const rows = [{type: 'session', id: native, cwd: dir, rlmDepth: 0}, user];
  await writeFile(path, rows.map(row => JSON.stringify(row)).join('\n') + '\n');
  const requests: Array<{path: string; body: any}> = [];
  const request: Request = async <T>(route: string, body: any) => {
    requests.push({path: route, body});
    if(route === '/api/events') {
      await writeFile(path, [...rows, {...user, id: 'new-user', parentId: user.id, message: {role: 'user', content: 'new question'}}]
        .map(row => JSON.stringify(row)).join('\n') + '\n');
      return {sessionId: 'session', conversationId: 'old-turn', overview: ''} as T;
    }
    if(route === '/api/bind-context') {
      assert.deepEqual(body, {agentType: 'prime-agent', nativeSessionId: native, nativeTurnId: user.id});
      return {context: ''} as T;
    }
    if(route === '/api/create-context')return {createContext: 'unwanted-new-user-token'} as T;
    if(route === '/api/search')return {ok: true, status: 'FOUND', data: {content: 'wrong turn'}} as T;
    throw new Error(route);
  };
  const result = await run(['search', 'old question'], request, {RLM_SESSION_ID: native, PRIME_AGENT_SESSION_DIR: dir});
  assert.equal(result.status, 'CONTEXT_MISSING');
  assert.deepEqual(requests.map(call => call.path), ['/api/events', '/api/bind-context']);
});
