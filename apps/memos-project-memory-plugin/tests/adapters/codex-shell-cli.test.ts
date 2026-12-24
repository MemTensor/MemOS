import assert from 'node:assert/strict';
import test from 'node:test';
import type { Request } from '../../src/cli/run.ts';
import { codexShellHook, codexShellCommand } from '../../src/adapters/codex-cli/shell.ts';

const args = ['search', 'shared query', '--format', 'json'];
const hook = { hook_event_name: 'PreToolUse', session_id: 'thread-a', turn_id: 'turn-a',
  tool_name: 'Bash', tool_use_id: 'exec-one', cwd: '/shared', tool_input: { command: "memos search 'shared query' --format json" } };
const host = { CODEX_THREAD_ID: 'thread-a', CODEX_SESSION_ID: 'thread-a', MEMOS_PM_CODEX_CALL_ID: 'exec-one' };

test('Codex Shell hook sends exact native ownership and argv privately, with only a public call reference in the command', async () => {
  const requests: unknown[] = [];
  const register: Request = async <T>(path: string, body: unknown) => {
    requests.push({path, body});
    return {registered: true} as T;
  };
  const reply = await codexShellHook('PreToolUse', hook, register);
  assert.deepEqual(requests, [{path:'/api/codex-shell-call', body:{sessionId:'thread-a', turnId:'turn-a', callId:'exec-one', args}}]);
  const serialized = JSON.stringify(reply);
  assert.match(serialized, /updatedInput/);
  assert.match(serialized, /exec-one/);
  assert.doesNotMatch(serialized, /thread-a|turn-a|MEMOS_PM_BIND_CONTEXT/);

  requests.length = 0;
  for (const command of ['ls', 'memos search "$QUERY"', 'memos search query | head', 'memos search foo && pwd']) {
    await codexShellHook('PreToolUse', {...hook, tool_input:{command}}, register);
  }
  assert.deepEqual(requests, []);
});

test('Codex CLI uses the same search entry on versions with and without a native shell call ID', async () => {
  for (const native of [{}, {CODEX_TOOL_CALL_ID: 'exec-one'}]) {
    const requests: string[] = [];
    const route: Request = async <T>(path: string, body: any) => {
      requests.push(path);
      if (path === '/api/codex-shell-context') {
        assert.deepEqual(body, {sessionId: 'thread-a', callId: 'exec-one', args});
        return {context: 'fixture-private'} as T;
      }
      if (path === '/api/bind-context') return {context: body.context} as T;
      assert.equal(path, '/api/search');
      assert.deepEqual(body, {context:'fixture-private',query:'shared query'});
      return {ok:true,status:'FOUND',data:{content:'match'},error:null} as T;
    };
    const result = await codexShellCommand(args, {...host, ...native}, route);
    assert.equal(result?.status, 'FOUND');
    assert.deepEqual(requests, ['/api/codex-shell-context','/api/bind-context','/api/search']);
    assert.doesNotMatch(JSON.stringify(result), /fixture-private/);
  }
});

test('Codex CLI rejects conflicting shell identities without requesting someone else’s ticket', async () => {
  const never: Request = async () => { throw new Error('unexpected network request'); };
  for (const env of [{...host,CODEX_TOOL_CALL_ID:'different'}, {...host,CODEX_SESSION_ID:'thread-b'}]) {
    const result = await codexShellCommand(args, env, never);
    assert.equal(result?.status,'CONTEXT_MISSING');
  }
});

test('Shell accepts quoted multi-line writes and never rewrites permission requests, shell syntax or unknown commands', async () => {
  const seen: unknown[] = [];
  const register: Request = async <T>(_path: string, body: unknown) => {
    seen.push(body); return {registered: true} as T;
  };
  const direct = "memos add 'line one\nline two'";
  const event = {...hook, tool_input:{command:direct}};
  assert.ok(await codexShellHook('PreToolUse',event,register));
  assert.deepEqual(seen, [{sessionId:'thread-a',turnId:'turn-a',callId:'exec-one',args:['add','line one\nline two']}]);
  seen.length = 0;
  for (const command of ['memos add abc\nmemos delete M','memos kb unknown', 'memos add "$(pwd)"', 'memos uninstall --agent foo && pwd']) {
    assert.equal(await codexShellHook('PreToolUse',{...hook,tool_input:{command}},register),undefined);
  }
  assert.equal(await codexShellHook('PermissionRequest',event,register),undefined);
  assert.equal(await codexShellHook('PreToolUse',{...hook,tool_input:{command:direct,sandbox_permissions:'require_escalated'}},register),undefined);
  assert.equal(seen.length,0);
});

test('missing Codex shell receipts report confirmed PreToolUse hook problems with actionable codes', async () => {
  for (const [reason, code, message] of [
    ['untrusted', 'CODEX_HOOK_APPROVAL_REQUIRED', /Review hooks/],
    ['disabled', 'CODEX_HOOK_DISABLED', /enable/i],
    ['missing', 'CODEX_HOOK_MISSING', /update.*integration/i],
  ] as const) {
    const paths: string[] = [];
    const route: Request = async <T>(path: string, body: unknown) => {
      paths.push(path);
      if (path === '/api/codex-shell-context') return {context: ''} as T;
      assert.equal(path, '/api/adapters/codex-cli/authorization');
      assert.equal(body, undefined, 'reuse the read-only GET endpoint');
      return {status: 'pending', issues: [{eventName: 'PreToolUse', reason}]} as T;
    };
    const result = await codexShellCommand(args, host, route);
    assert.equal(result?.status, 'CONTEXT_MISSING');
    assert.deepEqual(result?.error, {code, message: result?.error?.message});
    assert.match(result?.error?.message ?? '', message);
    assert.doesNotMatch(result?.error?.message ?? '', /retry/i);
    assert.deepEqual(paths, ['/api/codex-shell-context', '/api/adapters/codex-cli/authorization']);
    paths.length = 0;
    const withoutCallId = await codexShellCommand(args, {CODEX_THREAD_ID: 'thread-a'}, route);
    assert.equal(withoutCallId?.error?.code, code);
    assert.deepEqual(paths, ['/api/adapters/codex-cli/authorization']);
  }
});

test('missing receipts do not blame Hook authorization without a confirmed PreToolUse issue', async () => {
  for (const authorization of [
    {status: 'active'}, {status: 'unknown'}, {status: 'pending'},
    {status: 'pending', issues: [{eventName: 'Stop', reason: 'untrusted'}]},
    new Error('inventory unavailable'),
  ]) {
    const route: Request = async <T>(path: string) => {
      if (path === '/api/codex-shell-context') return {context: ''} as T;
      assert.equal(path, '/api/adapters/codex-cli/authorization');
      if (authorization instanceof Error) throw authorization;
      return authorization as T;
    };
    const result = await codexShellCommand(args, host, route);
    assert.equal(result?.status, 'CONTEXT_MISSING');
    assert.equal(result?.error?.code, 'CODEX_SHELL_CONTEXT_MISSING');
    assert.doesNotMatch(result?.error?.message ?? '', /must.*trust|approval.*required|retry/i);
  }
});

test('conflicting Codex identities are distinguished before any ticket or authorization request', async () => {
  const route: Request = async () => { throw new Error('must not request'); };
  const result = await codexShellCommand(args, {...host, CODEX_SESSION_ID: 'other'}, route);
  assert.equal(result?.error?.code, 'CODEX_IDENTITY_MISMATCH');
  assert.doesNotMatch(result?.error?.message ?? '', /retry/i);
});
