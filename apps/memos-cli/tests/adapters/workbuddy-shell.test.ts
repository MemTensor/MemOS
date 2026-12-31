import assert from 'node:assert/strict';
import test from 'node:test';
import { hostShellHook, hostShellCommand } from '../../src/adapters/_shared/shell.ts';
import { hookEvents } from '../../src/adapters/_shared/hooks.ts';
import { ShellCalls } from '../../src/server/shell-calls.ts';
import type { Request } from '../../src/cli/run.ts';

const input = { session_id: 'session', generation_id: 'round', tool_use_id: 'call', call_id: 'call',
    tool_name: 'Bash', tool_input: { command: 'memos space list --scope project', description: 'list bindings' } };
const args = ['space', 'list', '--scope', 'project'];

test('WorkBuddy desktop binds a standalone Bash command once and preserves host approval', async () => {
    assert.ok(hookEvents.workbuddy.includes('PreToolUse'));
    const calls = new ShellCalls(async owner => {
        assert.equal(owner.agentType, 'workbuddy');
        assert.equal(owner.nativeSessionId, 'session');
        assert.equal(owner.nativeTurnId, 'round');
        return { context: 'private-context' };
    });
    const request: Request = async <T>(path: string, body: any, headers?: Record<string, string>) => {
        if (path === '/api/shell-call') return await calls.register(body) as T;
        if (path === '/api/shell-context') return await calls.redeem(body) as T;
        if (path === '/api/bind-context') return { context: body.context } as T;
        assert.equal(path, '/api/spaces/list');
        assert.deepEqual(body, { scope: 'project' });
        assert.equal(headers?.['x-memos-context'], 'private-context');
        return { ok: true, status: 'FOUND', data: { spaces: [] } } as T;
    };
    const decision: any = await hostShellHook('workbuddy', 'PreToolUse', input, request);
    const output = decision.hookSpecificOutput;
    assert.equal(output.hookEventName, 'PreToolUse');
    assert.equal(output.permissionDecision, undefined);
    assert.equal(output.updatedInput.description, input.tool_input.description);
    assert.doesNotMatch(output.updatedInput.command, /private-context/);
    const carrier = /^MEMOS_PM_TOOL_CALL='([^']+)' memos space list --scope project$/.exec(output.updatedInput.command)![1];
    const env = { MEMOS_PM_TOOL_CALL: carrier };
    assert.equal((await hostShellCommand(['space','list','--scope','account'], env, request))?.status, 'CONTEXT_MISSING');
    assert.equal((await hostShellCommand(args, env, request))?.status, 'FOUND');
    assert.equal((await hostShellCommand(args, env, request))?.status, 'CONTEXT_MISSING');
    calls.clear();
});

test('WorkBuddy does not register unrelated, compound, background, subagent or ambiguous calls', async () => {
    let registered = 0;
    const request: Request = async <T>() => { registered++; return { registered: true } as T; };
    for (const change of [{ tool_name: 'Read' }, { generation_id: undefined }, { agent_id: 'child' },
        { call_id: 'other' }, { tool_input: { command: 'memos search x | cat' } },
        { tool_input: { command: 'memos add "$HOME"' } }, { tool_input: { ...input.tool_input, run_in_background: true } }]) {
        await hostShellHook('workbuddy', 'PreToolUse', { ...input, ...change }, request);
    }
    assert.equal(registered, 0);
});

test('WorkBuddy retires a cancelled Bash receipt even without the original input', async () => {
    const calls = new ShellCalls(async () => ({ context: 'private-context' }));
    const request: Request = async <T>(path: string, body: any) => {
        if (path === '/api/shell-call') return await calls.register(body) as T;
        assert.equal(path, '/api/shell-call/end');
        return calls.end(body) as T;
    };
    const decision: any = await hostShellHook('workbuddy', 'PreToolUse', input, request);
    assert.match(decision.hookSpecificOutput.updatedInput.command, /MEMOS_PM_TOOL_CALL=/);
    await hostShellHook('workbuddy', 'PostToolUseFailure', { ...input, tool_input: {} }, request);
    const identity = { agentType: 'workbuddy', sessionId: 'session', callId: 'call', args };
    assert.equal((await calls.redeem(identity)).context, '');
    calls.clear();
});
