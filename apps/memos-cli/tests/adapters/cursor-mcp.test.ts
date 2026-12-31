import test from 'node:test';
import assert from 'node:assert/strict';
import { cursorMcpHook, cursorMcpRequest } from '../../src/adapters/cursor-cli/mcp.ts';
import { mcpCallSignature, ShellCalls } from '../../src/server/shell-calls.ts';

const tool = 'search_project_memory';
const base = { conversation_id: 'session', generation_id: 'turn', tool_use_id: 'call' };
const pre = { ...base, tool_name: 'MCP:' + tool, tool_input: { query: 'same' } };

function fixture(t: test.TestContext) {
    const calls = new ShellCalls(async input => ({ context: input.nativeTurnId === 'turn' ? 'private' : '' }), mcpCallSignature);
    t.after(() => calls.clear());
    const request = async (path: string, body: any) => {
        assert.equal(body.agentType, 'cursor-cli');
        switch (path) {
            case '/api/cursor-mcp/register': return calls.register(body);
            case '/api/cursor-mcp/redeem': return calls.redeemKey(body.agentType, body.key, body.args);
            case '/api/cursor-mcp/end': return calls.end(body);
            default: throw new Error(path);
        }
    };
    const prepare = async (id = base.tool_use_id) => {
        const identity = { ...base, tool_use_id: id };
        const decision = await cursorMcpHook('preToolUse', { ...pre, ...identity }, request);
        const args = { ...pre.tool_input, ...decision?.updated_input };
        const before = { ...identity, tool_name: tool, mcp_server_name: 'memos', tool_input: JSON.stringify(args) };
        const register = (extra = {}) => cursorMcpHook('beforeMCPExecution', { ...before, ...extra }, request);
        const read = (extra = {}) => cursorMcpRequest({ method: 'tools/call', params: { name: tool, arguments: args, ...extra } }, request)!.context();
        return { args, register, read };
    };
    return { prepare, request, calls };
}

test('Cursor requires a matching MemOS provider, turn, call, arguments and unambiguous metadata', async t => {
    const { prepare, request } = fixture(t);
    for (const changes of [{ generation_id: '' }, { generation_id: 'session' }, { agent_id: 'child' },
        { sessionId: 'foreign' }, { promptId: 'foreign' }, { parent_tool_call_id: 'parent' },
        { mcp_server_name: 'other' }, { tool_name: 'MCP:unknown' }, { tool_input: { query: 'same', __memos_cursor_call: 'user' } }])
        assert.equal(await cursorMcpHook('preToolUse', { ...pre, ...changes }, request), undefined);
    const a = await prepare();
    assert.equal(await a.read(), '');
    for (const changes of [{ mcp_server_name: 'other' }, { tool_use_id: 'wrong' }, { conversation_id: 'wrong' },
        { tool_input: '{' }, { agent_id: 'child' }, { tool_input_truncated: true }]) {
        await a.register(changes);
        assert.equal(await a.read(), '');
    }
    await a.register();
    assert.equal(await a.read({ arguments: { ...a.args, query: 'altered' } }), '');
    assert.equal(await a.read({ _meta: { sessionId: 'untrusted' } }), '');
    assert.equal(await a.read({ name: 'list_topics', arguments: { __memos_cursor_call: a.args.__memos_cursor_call } }), '');
    assert.equal(await a.read({ _meta: { progressToken: 3 } }), 'private');
    await a.register();
    assert.equal(await a.read(), '');
    const stale = await prepare('expired');
    await stale.register({ generation_id: 'previous' });
    assert.equal(await stale.read(), '');
});

test('Cursor retires failures, strips private fields and isolates concurrent identical requests', async t => {
    const { prepare, request, calls } = fixture(t);
    const a = await prepare('first'), b = await prepare('second');
    await Promise.all([a.register(), b.register()]);
    assert.notDeepEqual(a.args, b.args);
    const failed = { ...pre, tool_use_id: 'first', tool_input: { ...a.args } };
    await cursorMcpHook('postToolUseFailure', failed, request);
    assert.deepEqual(failed.tool_input, pre.tool_input);
    assert.equal(await a.read(), '');
    assert.deepEqual((await Promise.all([b.read(), b.read()])).sort(), ['', 'private']);
    const pending = await prepare('pending');
    await pending.register();
    calls.reconcile('cursor-cli', 'session', () => 'next');
    assert.equal(await pending.read(), '');
    const aborted = await prepare('aborted');
    await aborted.register();
    await cursorMcpHook('postToolUseFailure', { ...pre, tool_use_id: 'aborted', tool_input: undefined }, request);
    assert.equal(await aborted.read(), '');
});
