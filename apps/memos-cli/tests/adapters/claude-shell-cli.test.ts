import test from 'node:test';
import assert from 'node:assert/strict';
import { hostShellCommand, hostShellHook } from '../../src/adapters/_shared/shell.ts';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { exportClaudeSession } from '../../src/adapters/claude-code/hooks.ts';
import { ShellCalls } from '../../src/server/shell-calls.ts';
import type { Request } from '../../src/cli/run.ts';

const agentType = 'claude-code';
const session = 'session-a';
const stable = JSON.stringify({ agentType, nativeSessionId: session });
const args = ['space', 'list', '--scope', 'project'];
const input = {
  session_id: session, prompt_id: 'prompt-a', tool_use_id: 'toolu_a', tool_name: 'Bash',
  tool_input: { command: 'memos space list --scope project', description: 'List project', timeout: 120000, run_in_background: false },
};

function fixture() {
  let active = input.prompt_id;
  const calls = new ShellCalls(async identity => ({
    context: identity.agentType === agentType && identity.nativeSessionId === session && identity.nativeTurnId === active
      ? 'private-' + active : '',
  }));
  const business: unknown[] = [];
  const request: Request = async <T>(path: string, body: any, headers?: Record<string, string>) => {
    switch (path) {
      case '/api/shell-call': return await calls.register(body) as T;
      case '/api/shell-context': return await calls.redeem(body) as T;
      case '/api/shell-call/end': return calls.end(body) as T;
      case '/api/bind-context': return { context: body.context } as T;
      case '/api/spaces/list':
        business.push({ body, context: headers?.['x-memos-context'] });
        return { ok: true, status: 'FOUND', data: {}, error: null } as T;
      default: throw new Error('unexpected request ' + path);
    }
  };
  async function admit(event = input) {
    const result: any = await hostShellHook(agentType, 'PreToolUse', event, request);
    assert.ok(result?.hookSpecificOutput?.updatedInput);
    const output = result.hookSpecificOutput;
    assert.equal(output.permissionDecision, undefined);
    assert.doesNotMatch(JSON.stringify(output), /private-|prompt-a|session-a/);
    const command = output.updatedInput.command;
    assert.deepEqual(output.updatedInput, { ...event.tool_input, command });
    assert.ok(command.endsWith(' ' + event.tool_input.command));
    const carrier = /^MEMOS_PM_TOOL_CALL='([^']+)' /.exec(command)![1]!;
    return { MEMOS_PM_TOOL_CALL: carrier, MEMOS_PM_BIND_SESSION: stable };
  }
  return { admit, request, business, advance() { active = 'next'; } };
}

test('Claude independently authorizes both Space queries after a delayed permission prompt', async t => {
  const host = fixture();
  const now = Date.now();
  const clock = t.mock.method(Date, 'now', () => now);
  const project = await host.admit();
  const account = await host.admit({ ...input, tool_use_id: 'toolu_b',
    tool_input: { ...input.tool_input, command: 'memos space list --scope account' } });
  clock.mock.mockImplementation(() => now + 276000);
  assert.equal((await hostShellCommand(args, project, host.request))?.status, 'FOUND');
  assert.equal((await hostShellCommand([...args.slice(0, 3), 'account'], account, host.request))?.status, 'FOUND');
  assert.equal((await hostShellCommand(args, project, host.request))?.status, 'CONTEXT_MISSING');
  assert.deepEqual(host.business, ['project', 'account'].map(scope => ({ body: { scope }, context: 'private-prompt-a' })));
});

test('Claude Bash does not pass a grandparent Codex tool ID to a new Codex process', async t => {
  const dir = await mkdtemp(join(tmpdir(), 'claude-env-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const parent = { CODEX_THREAD_ID: 'outer', CODEX_TOOL_CALL_ID: 'outer-call' };
  const file = join(dir, 'nested');
  await exportClaudeSession(session, { ...parent, CLAUDE_ENV_FILE: file });
  const script = await readFile(file, 'utf8');
  assert.match(script, /^unset CODEX_TOOL_CALL_ID$/m);
  assert.doesNotMatch(script, /outer-call|unset CODEX_THREAD_ID/);
  const standalone = join(dir, 'standalone');
  await exportClaudeSession(session, { CLAUDE_ENV_FILE: standalone });
  assert.doesNotMatch(await readFile(standalone, 'utf8'), /CODEX/);
});

test('Claude under Codex redeems only its own registered call, once', async () => {
  const host = fixture();
  const env = { ...await host.admit(), CLAUDE_CODE_SESSION_ID: session,
    CODEX_THREAD_ID: 'outer', CODEX_SESSION_ID: 'outer', CODEX_TOOL_CALL_ID: 'outer-call' };
  for (const change of [{ MEMOS_PM_BIND_SESSION: undefined }, { CLAUDE_CODE_SESSION_ID: 'other' },
    { MEMOS_PM_BIND_CONTEXT: 'foreign' }, { DSH_SESSION_ID: 'foreign' }, { MEMOS_PM_TOOL_CALL: '' }]) {
    assert.equal((await hostShellCommand(args, { ...env, ...change }, host.request))?.status, 'CONTEXT_MISSING');
  }
  for (const id of ['', 'explicit']) {
    const result = await hostShellCommand(args, { ...env, MEMOS_PM_CODEX_CALL_ID: id }, host.request);
    assert.equal(result?.error?.code, 'CONTEXT_MISMATCH');
  }
  assert.equal((await hostShellCommand(args, env, host.request))?.status, 'FOUND');
  assert.equal((await hostShellCommand(args, env, host.request))?.status, 'CONTEXT_MISSING');
  assert.deepEqual(host.business, [{ body: { scope: 'project' }, context: 'private-prompt-a' }]);
});

test('Claude rejects session conflicts, changed arguments, expired, completed and superseded calls', async t => {
  const host = fixture();
  const env = await host.admit();
  for (const bad of [undefined, 'bad', '{}', stable.replace(session, 'other'), stable.replace(agentType, 'cursor-cli')]) {
    assert.equal((await hostShellCommand(args, { ...env, MEMOS_PM_BIND_SESSION: bad }, host.request))?.status, 'CONTEXT_MISSING');
  }
  for (const other of [{ MEMOS_PM_BIND_CONTEXT: 'another' }, { CLAUDE_CODE_SESSION_ID: 'other' }]) {
    assert.equal((await hostShellCommand(args, { ...env, ...other }, host.request))?.status, 'CONTEXT_MISSING');
  }
  assert.equal((await hostShellCommand(['space', 'create'], env, host.request))?.status, 'CONTEXT_MISSING');
  await hostShellHook(agentType, 'PostToolUse', input, host.request);
  assert.equal((await hostShellCommand(args, env, host.request))?.status, 'CONTEXT_MISSING');
  const expired = await host.admit({ ...input, tool_use_id: 'expired' });
  const now = Date.now();
  const clock = t.mock.method(Date, 'now', () => now + 3600000);
  assert.equal((await hostShellCommand(args, expired, host.request))?.status, 'CONTEXT_MISSING');
  clock.mock.restore();
  const delayed = await host.admit({ ...input, tool_use_id: 'delayed' });
  host.advance();
  assert.equal((await hostShellCommand(args, delayed, host.request))?.status, 'CONTEXT_MISSING');
  assert.deepEqual(host.business, []);
});

test('Claude uses only a native prompt and single literal Bash command, leaving MCP and other tools alone', async () => {
  const requests: string[] = [];
  const request: Request = async <T>(path: string) => { requests.push(path); return {} as T; };
  for (const change of [
    { tool_name: 'mcp__memos__list_topics' }, { tool_use_id: '' }, { session_id: '' },
    { prompt_id: '', turn_id: 'another' }, { agent_id: 'child' },
    { tool_input: { command: 'memos space list && pwd' } }, { tool_input: { command: 'memos search "$HOME"' } },
    { tool_input: { command: 'echo hello' } },
  ]) {
    const result = await hostShellHook(agentType, 'PreToolUse', { ...input, ...change }, request);
    if (change.tool_name || change.tool_input) assert.equal(result, undefined);
  }
  assert.deepEqual(requests, []);
});

test('Claude subscribes to failures and revokes unspent calls even with changed tool input', async () => {
  const {hookEvents} = await import('../../src/adapters/_shared/hooks.ts');
  assert.ok(hookEvents[agentType]!.includes('PostToolUseFailure'));
  const host = fixture();
  const env = await host.admit();
  await hostShellHook(agentType, 'PostToolUseFailure', {...input, tool_input: {}, is_interrupt:true}, host.request);
  assert.equal((await hostShellCommand(args, env, host.request))?.status, 'CONTEXT_MISSING');
  assert.deepEqual(host.business, []);
});

test('Claude batch completion retires denied commands without touching unrelated calls', async () => {
  const {claudeShellHook} = await import('../../src/adapters/claude-code/shell-hook.ts');
  const {hookEvents} = await import('../../src/adapters/_shared/hooks.ts');
  assert.ok(hookEvents[agentType]!.includes('PostToolBatch'));
  const host = fixture();
  const denied = await host.admit();
  const unrelated = await host.admit({...input, tool_use_id:'unrelated'});
  await claudeShellHook('PostToolBatch', {session_id:session, tool_calls:[
    {...input, tool_response:'denied'}, {...input,tool_name:'Read',tool_use_id:'unrelated'},
  ]}, host.request);
  assert.equal((await hostShellCommand(args, denied, host.request))?.status, 'CONTEXT_MISSING');
  assert.equal((await hostShellCommand(args, unrelated, host.request))?.status, 'FOUND');
});

test('a duplicate Claude callback cannot spend a pending authorization', async () => {
  const host = fixture();
  const original = await host.admit();
  const duplicate: any = await hostShellHook(agentType, 'PreToolUse', input, host.request);
  assert.equal(duplicate.hookSpecificOutput.updatedInput.command, "MEMOS_PM_TOOL_CALL='' " + input.tool_input.command);
  assert.equal((await hostShellCommand(args, original, host.request))?.status, 'FOUND');
});

test('a successful Claude Bash tool and its batch require only one end request', async () => {
  const {claudeShellHook} = await import('../../src/adapters/claude-code/shell-hook.ts');
  const requests: string[] = [];
  const request: Request = async <T>(path: string) => { requests.push(path); return {} as T; };
  await claudeShellHook('PostToolUse', {...input, tool_response:{stdout:'ok', interrupted:false}}, request);
  await claudeShellHook('PostToolBatch', {session_id:session, tool_calls:[input]}, request);
  assert.deepEqual(requests, ['/api/shell-call/end']);
});
