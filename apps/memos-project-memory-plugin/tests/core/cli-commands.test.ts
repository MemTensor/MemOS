import { test } from 'node:test';
import assert from 'node:assert/strict';
import { run, type Request } from '../../src/cli/run.ts';

test('both search argument forms preserve the literal query and current turn', async () => {
  const query = "项目 'alpha' 的决定？";
  const requests: Array<{path: string; body: unknown}> = [];
  const request: Request = async <T>(path: string, body: unknown) => {
    requests.push({path, body});
    return { ok: true, status: 'FOUND', data: { content: 'answer' }, error: null } as T;
  };
  const identity = ['--session-id', 'session', '--conversation-id', 'turn'];
  for (const args of [[query, ...identity], [...identity, '--query', query]]) {
    assert.equal((await run(['search', ...args], request, {})).status, 'FOUND');
  }
  const expected = {path: '/api/search', body: {sessionId: 'session', conversationId: 'turn', query}};
  assert.deepEqual(requests, [expected, expected]);
});

test('invalid or retired commands never contact the local service', async () => {
  const requests: string[] = [];
  const request: Request = async <T>(path: string) => { requests.push(path); return {} as T; };
  for (const args of [
    ['spaces'], ['create', '--context', 'c', '--name', 'n', '--domain', 'd'],
    ['bind', '--space-id', 'x'], ['unbind', '--space-id', 'x'],
    ['search', '--session-id', 's', '--conversation-id', 't', 'first', '--query', 'second'],
    ['search', '--session-id', 's', '--conversation-id', 't', 'first', 'second'],
  ]) {
    assert.equal((await run(args, request, {MEMOS_PM_BIND_CONTEXT: 'c'})).ok, false, args.join(' '));
  }
  assert.deepEqual(requests, []);
});

test('search accepts identity from environment without requiring the Skill to pass routing flags', async () => {
  const requests: unknown[] = [];
  const request: Request = async <T>(path: string, body: unknown) => {
    requests.push({path, body});
    return {ok: true, status: 'EMPTY', data: {content: ''}} as T;
  };
  const result = await run(['search', 'related decision'], request, {MEMOS_PM_SESSION_ID: 's', MEMOS_PM_CONVERSATION_ID: 't'});
  assert.equal(result.status, 'EMPTY');
  assert.deepEqual(requests, [{path: '/api/search', body: {sessionId: 's', conversationId: 't', query: 'related decision'}}]);
});
