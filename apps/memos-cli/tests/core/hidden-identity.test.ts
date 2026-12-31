import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, appendFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { codexProject, PluginService, configureAgent } from '../helpers/configured-service.ts';
import { run, type Request } from '../../src/cli/run.ts';

async function fixture(t: TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-hidden-identity-'));
    const roots = join(home, 'rollouts'), cwd = join(home, 'project');
    await mkdir(roots); await mkdir(cwd);
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [roots] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-key' });
    const calls: string[] = [];
    service.cloud.call = async (endpoint, _input, _identity) => {
        calls.push(endpoint);
        if (endpoint === 'get/memory') return { topic_detail_list: [] } as any;
        if (endpoint === 'search/memory') return { content: '个人记忆\nPERSONAL\n\n项目记忆\nPROJECT' } as any;
        throw new Error('unexpected fixture cloud call: ' + endpoint);
    };
    const request: Request = async <T>(path: string, body: any): Promise<T> => {
        if (path === '/api/bind-context') return await service.bindContext(body) as T;
        if (path === '/api/search') return await service.search(body) as T;
        throw new Error('unexpected fixture route: ' + path);
    };
    const open = async (nativeSessionId: string, nativeTurnId: string, agentType = 'qwen-code') => {
        service.store.bindProject('Project', cwd, 'space', service.config.value.baseUrl, agentType);
        const identity = { agentType, nativeSessionId, nativeTurnId, cwd, event: 'turn-start' as const };
        const context = await service.createContext(identity);
        const result = await service.event(identity);
        return { identity, token: context.createContext, result };
    };
    return { service, home, roots, cwd, calls, request, open };
}

test('routing identities stay structured and are never rendered in model context', async t => {
    const f = await fixture(t);
    const { identity, token } = await f.open('same-session', 'turn-one');
    const creation = await f.service.createContext(identity);
    assert.deepEqual(Object.keys(creation), ['createContext', 'mcpContext']);
    assert.equal(creation.createContext, token);
    const result = await f.service.event({ ...identity, userInput: 'this turn input' });
    assert.ok(result.sessionId && result.conversationId);
    assert.equal(Object.hasOwn(result, 'identifiers'), false);
    assert.equal(result.context, '个人记忆\nPERSONAL\n\n项目记忆\nPROJECT');
    assert.doesNotMatch(result.context, /session-id:|conversation-id:|create-context:|MEMOS_PM_BIND_CONTEXT/);
    for (const value of [token, result.sessionId, result.conversationId!]) assert.ok(!result.context.includes(value));
});

test('session-only Agent CLI calls cannot silently select the newest turn', async t => {
    const f = await fixture(t);
    await f.open('same-session', 'turn-one');
    await f.open('same-session', 'turn-two');
    const before = f.calls.length;
    const result = await run(['search', 'same text'], f.request, {
        MEMOS_PM_BIND_SESSION: JSON.stringify({ agentType: 'qwen-code', nativeSessionId: 'same-session' }),
    });
    assert.equal(result.status, 'CONTEXT_MISSING');
    assert.equal(f.calls.length, before);
    assert.deepEqual(await f.service.bindContext({ agentType: 'qwen-code', nativeSessionId: 'same-session' }), { context: '' });
});

test('empty or stale execution carriers reject every business entry without personal fallback', async t => {
    const f = await fixture(t), turn = await f.open('session', 'one');
    await f.service.event({ ...turn.identity, event: 'turn-end' });
    const before = f.calls.length;
    for (const context of ['', turn.token]) for (const args of [
        ['search', 'question'], ['add', 'material'], ['space', 'list'],
        ['config', 'get', 'platform.base_url'], ['kb', 'list-file', '--kb-id', 'kb'],
    ]) {
        const result = await run(args, f.request, { MEMOS_PM_BIND_CONTEXT: context });
        assert.equal(result.status, 'CONTEXT_MISSING', args.join(' '));
    }
    assert.equal(f.calls.length, before);
});

test('exact tokens distinguish Agent and sessions sharing a directory and reject identity overrides', async t => {
    const f = await fixture(t);
    const a = await f.open('same-session', 'same-turn'), b = await f.open('other-session', 'same-turn');
    const otherAgent = await f.open('same-session', 'same-turn', 'factory-droid');
    assert.equal(new Set([a.token, b.token, otherAgent.token]).size, 3);
    for (const turn of [a, b, otherAgent]) {
        const env = { MEMOS_PM_BIND_CONTEXT: turn.token,
            MEMOS_PM_BIND_SESSION: JSON.stringify({ agentType: turn.identity.agentType, nativeSessionId: turn.identity.nativeSessionId }) };
        assert.equal((await run(['search', 'same text'], f.request, env)).status, 'FOUND');
        const overrides = await run(['search', 'same text', '--session-id', b.result.sessionId,
            '--conversation-id', b.result.conversationId!], f.request, env);
        assert.equal(overrides.ok, false);
    }
    assert.equal((await run(['search', 'same text'], f.request, {
        MEMOS_PM_BIND_CONTEXT: a.token,
        MEMOS_PM_BIND_SESSION: JSON.stringify({ agentType: 'qwen-code', nativeSessionId: 'other-session' }),
    })).status, 'CONTEXT_MISSING');
    assert.equal((await run(['search', 'same text'], f.request, { CODEX_THREAD_ID: 'unknown-session' })).status, 'CONTEXT_MISSING');
});

test('all token consumers reject completed turns while unbound space creation remains possible', async t => {
    const f = await fixture(t), old = await f.open('same-session', 'turn-one');
    // Native completion can be observed by the collector before the creation hook.
    await f.service.event({ ...old.identity, event: 'turn-end' });
    assert.equal(await f.service.projectContext(old.token), undefined);
    assert.equal((await f.service.search({ context: old.token, query: 'old' })).status, 'CONTEXT_MISSING');
    assert.equal((await f.service.bindDialog({ context: old.token, spaceId: 'unexpected' })).status, 'CONTEXT_MISSING');
    const next = await f.open('same-session', 'turn-two');
    assert.deepEqual(await f.service.bindContext({ agentType: 'qwen-code', nativeSessionId: 'same-session', nativeTurnId: 'turn-one' }), { context: '' });
    assert.deepEqual(await f.service.bindContext({ agentType: 'qwen-code', nativeSessionId: 'same-session', nativeTurnId: 'turn-two' }), { context: next.token });
    configureAgent(f.home, 'kimi-code');
    const unbound = await f.service.createContext({ agentType: 'kimi-code', nativeSessionId: 'unbound', cwd: f.cwd, event: 'turn-start', nativeTurnId: 'one' });
    assert.ok(await f.service.projectContext(unbound.createContext), 'identity-only unbound hosts must still be able to create/bind a space');
});

test('Codex hidden resolver admits only an exact current unfinished rollout turn', async t => {
    const f = await fixture(t);
    const nativeProject = codexProject(f.service.store, f.cwd, ['codex-native']);
    f.service.store.bindProject('Project', f.cwd, 'space', f.service.config.value.baseUrl, 'codex-cli', '', false, nativeProject);
    f.service.store.db.exec("UPDATE agent_capture_periods SET startedAt='2025-01-01T00:00:00.000Z'; UPDATE capture_windows SET startedAt='2025-01-01T00:00:00.000Z'");
    const timestamp = new Date().toISOString();
    const rows = (values: object[]) => values.map(payload => JSON.stringify({ ...payload, timestamp })).join('\n') + '\n';
    const path = join(f.roots, 'rollout-native.jsonl');
    await writeFile(path, rows([
        { type: 'session_meta', payload: { id: 'codex-native', cwd: f.cwd, source: 'cli' } },
        { type: 'event_msg', payload: { type: 'task_started', turn_id: 'one' } },
        { type: 'response_item', payload: { type: 'message', id: 'user-one', role: 'user', content: 'same question' } },
    ]));
    const exact = { agentType: 'codex-cli', nativeSessionId: 'codex-native', nativeTurnId: 'one' };
    const first = await f.service.bindContext(exact);
    assert.ok(first.context);
    assert.equal((await f.service.search({ context: first.context, query: 'same question' })).status, 'FOUND');
    await appendFile(path, rows([
        { type: 'event_msg', payload: { type: 'task_complete', turn_id: 'one' } },
        { type: 'event_msg', payload: { type: 'task_started', turn_id: 'two' } },
        { type: 'response_item', payload: { type: 'message', id: 'user-two', role: 'user', content: 'same question' } },
    ]));
    const second = await f.service.bindContext({ ...exact, nativeTurnId: 'two' });
    assert.ok(second.context);
    assert.notEqual(first.context, second.context);
    assert.deepEqual(await f.service.bindContext(exact), { context: '' });
    assert.equal((await f.service.search({ context: first.context, query: 'old' })).status, 'CONTEXT_MISSING');
    assert.equal(f.service.store.rows('SELECT * FROM codex_context_reservations').length, 0,
        'untrusted or unknown MCP metadata must not create lifecycle reservations');
});

test('unbound Codex saves local turns without sending them to the cloud', async t => {
    const f = await fixture(t);
    configureAgent(f.home, 'codex-cli');
    t.mock.method(f.service['automaticSpace'], 'ensure', async () => {});
    const timestamp = new Date().toISOString();
    const path = join(f.roots, 'rollout-unbound.jsonl');
    await writeFile(path, [
        { type: 'session_meta', payload: { id: 'unbound', cwd: f.cwd, source: 'cli' } },
        { type: 'event_msg', payload: { type: 'task_started', turn_id: 'one' } },
        { type: 'response_item', payload: { type: 'message', id: 'user-one', role: 'user', content: 'private unbound body' } },
    ].map(row => JSON.stringify({ ...row, timestamp })).join('\n') + '\n');
    const result = await f.service.bindContext({ agentType: 'codex-cli', nativeSessionId: 'unbound', nativeTurnId: 'one' });
    assert.ok(result.context);
    assert.ok(await f.service.projectContext(result.context));
    assert.equal(f.service.store.rows('SELECT * FROM traces').length, 1);
    assert.equal(f.service.store.rows('SELECT * FROM sessions').length, 1);
    assert.equal(f.service.store.rows('SELECT * FROM batch_deliveries').length, 0);
    assert.equal(f.calls.length, 0);
});

test('Codex shell searches redeem one exact call in its originating live rollout turn', async t => {
    const f = await fixture(t);
    configureAgent(f.home, 'codex-cli');
    t.mock.method(f.service['automaticSpace'], 'ensure', async () => {});
    const { createLocalServer } = await import('../../src/server/http.ts');
    const { once } = await import('node:events');
    const server = createLocalServer(f.service);
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    t.after(() => new Promise<void>(resolve => server.close(() => resolve())));
    const post = async (path: string, body: unknown) => {
        const response = await fetch(`http://127.0.0.1:${address.port}/api/codex-shell-${path}`, {
            method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
        });
        assert.equal(response.status, 200);
        return response.json() as Promise<{ context?: string; registered?: boolean }>;
    };
    const rows = (events: object[]) => events.map(event => JSON.stringify({timestamp: new Date().toISOString(), ...event})).join('\n') + '\n';
    const track = (session: string) => join(f.roots, 'rollout-' + session + '.jsonl');
    const nativeProject = codexProject(f.service.store, f.cwd, ['a', 'b']);
    f.service.store.bindProject('Project', f.cwd, 'space', f.service.config.value.baseUrl, 'codex-cli', '', false, nativeProject);
    for (const session of ['a', 'b']) {
        await writeFile(track(session), rows([
            {type: 'session_meta', payload: {id: session, cwd: f.cwd, source: 'cli'}},
            {type: 'event_msg', payload: {type: 'task_started', turn_id: 'first'}},
            {type: 'response_item', payload: {type: 'message', role: 'user', content: 'query', id: 'first-user'}},
        ]));
    }
    assert.equal(f.service.store.rows('SELECT token FROM create_contexts').length, 0);
    const args = ['search', 'same query', '--limit', '2', '--format', 'json'];
    const call = {sessionId: 'a', callId: 'same-call', args};
    const register = (id = call.callId, turnId = 'first') => post('call', {...call, callId: id, turnId});
    assert.deepEqual(await register(), {registered: true});
    assert.deepEqual(await post('call', {...call, args: ['unknown','query'], callId: 'unsupported', turnId:'first'}), {registered: false});
    assert.deepEqual(await post('context', {...call, sessionId: 'b'}), {context: ''});
    assert.deepEqual(await post('context', {...call, args: args.slice(0,2)}), {context: ''});
    assert.deepEqual(await post('call', {...call, sessionId:'b', turnId:'first'}), {registered: true});
    const replies = await Promise.all([post('context', call), post('context', call)]);
    const tokens = replies.map(reply => reply.context).filter(Boolean);
    assert.equal(tokens.length, 1);
    const flush = t.mock.method(f.service.codex, 'flush');
    assert.deepEqual(await register('next-step'), {registered:true});
    assert.deepEqual(await post('context', {...call,callId:'next-step'}), {context: tokens[0]});
    assert.equal(flush.mock.callCount(), 0, 'same-turn command reuses verified token without rediscovering all rollouts');
    flush.mock.restore();
    const other = await post('context', {...call, sessionId:'b'});
    assert.ok(other.context);
    assert.notEqual(other.context, tokens[0]);
    assert.deepEqual(await post('context', call), {context: ''});
    assert.deepEqual(await register(), {registered: false}, 'duplicate registration must not rearm a spent call');
    assert.deepEqual(await register('delayed'), {registered: true});
    assert.deepEqual(await register('ended'), {registered: true});
    assert.deepEqual(await post('call/end', {...call, callId:'ended'}), {});
    assert.deepEqual(await post('context', {...call, callId:'ended'}), {context: ''});
    await appendFile(track('a'), rows([
        {type: 'event_msg', payload: {type: 'task_complete', turn_id:'first'}},
        {type: 'event_msg', payload: {type: 'task_started', turn_id:'next'}},
        {type: 'response_item', payload: {type: 'message', role:'user', content:'same query', id:'second-user'}},
    ]));
    assert.deepEqual(await register('delayed','next'), {registered: false});
    assert.deepEqual(await post('context', {...call, callId:'delayed'}), {context:''});
    assert.deepEqual(await register('new-call','next'), {registered:true});
    const now = Date.now();
    t.mock.method(Date, 'now', () => now + 60 * 60_000);
    assert.deepEqual(await post('context', {...call, callId:'new-call'}), {context:''});
});

test('Claude turn changes and session closure retire pending calls without revoking newer or parallel turns', async t => {
    const f = await fixture(t);
    configureAgent(f.home, 'claude-code');
    t.mock.method(f.service['automaticSpace'], 'ensure', async () => {});
    const agentType = 'claude-code', calls = f.service.shellCalls;
    const event = (nativeSessionId: string, nativeTurnId: string, event: 'turn-start' | 'turn-end' | 'session-end') =>
        f.service.createContext({agentType, nativeSessionId, nativeTurnId, cwd:f.cwd, event});
    const item = (sessionId: string, turnId: string, callId: string) =>
        ({agentType, sessionId, turnId, callId, args:['space','list']});
    await event('A', 'one', 'turn-start');
    await event('B', 'one', 'turn-start');
    const parallel = item('B','one','same');
    assert.ok((await calls.register(parallel)).registered);
    for (let i = 0; i < 1023; i++) assert.ok((await calls.register(item('A','one',String(i)))).registered);
    await event('A','two','turn-start');
    const next = item('A','two','next');
    assert.ok((await calls.register(next)).registered);
    assert.equal((await calls.register(item('A','two','0'))).registered, false);
    await event('A','one','turn-end');
    assert.ok((await calls.redeem(next)).context);
    const last = item('A','two','last');
    await calls.register(last);
    await event('A','two','session-end');
    assert.equal((await calls.redeem(last)).context, '');
    assert.ok((await calls.redeem(parallel)).context);
});
