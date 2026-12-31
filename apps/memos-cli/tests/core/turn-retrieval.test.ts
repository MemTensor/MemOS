import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { accountSpaces, PluginService } from '../helpers/configured-service.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';
import type { SearchResult } from '../../src/server/service.ts';

const found = (content: string): SearchResult => ({ ok: true, status: content ? 'FOUND' : 'EMPTY', data: { content }, error: null });
function deferred<T>() { let resolve!: (value: T) => void; const promise = new Promise<T>(done => { resolve = done; }); return { promise, resolve }; }
async function setup(t: TestContext) {
    const home = await mkdtemp(join(tmpdir(), 'pm-turn-retrieval-'));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-key' }); accountSpaces(service, 'space');
    const project = service.store.bindProject('Project', '/fixture/project', 'space', service.config.value.baseUrl, 'qwen-code');
    service.overview = () => 'CACHED_OVERVIEW';
    const event = (turnKey: string, userInput?: string): AgentEvent => ({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/fixture/project', event: 'turn-start', turnKey, ...(userInput !== undefined ? { userInput } : {}) });
    return { service, project, event };
}

test('a submitted input searches with the current identity and injects the existing combined search content', async t => {
    const { service, event } = await setup(t);
    const content = '个人记忆\n- personal result\n\n项目记忆\n- project result';
    let calls = 0;
    service.cloud.call = async (endpoint, input, identity) => {
        assert.equal(endpoint, 'search/memory');
        const body = input as Record<string, unknown>;
        assert.equal(body.query, '  原始用户输入  ');
        assert.deepEqual(body.space_ids, ['space']);
        const current = service.store.session(identity!.sessionId!)!;
        assert.equal(identity!.conversationId, current.currentTurnId);
        assert.equal(identity!.agentType, 'qwen-code');
        calls++;
        return { content } as any;
    };
    const result = await service.event(event('one', '  原始用户输入  '));
    assert.equal(calls, 1);
    assert.deepEqual(result.retrieval, { status: 'FOUND', content });
    assert.equal(result.context, content);
    assert.equal(Object.hasOwn(result, 'identifiers'), false);
    assert.doesNotMatch(result.context, /CACHED_OVERVIEW/);
    assert.equal(service.store.session(result.sessionId)!.overviewDelivered, 0);
});

test('changing the cloud username invalidates same-turn recall without changing the session', async t => {
    const { service, event } = await setup(t);
    const calls: string[] = [];
    service.cloud.call = async (_endpoint, input) => {
        const name = (input as {user_id:string}).user_id;
        calls.push(name);
        return { content: name } as any;
    };
    service.configure({ uploadUserId: 'Alice' });
    const first = await service.event(event('one', 'question'));
    service.configure({ uploadUserId: 'Bob' });
    const trace = await service.event({ ...event('one'), event: 'trace-available' });
    assert.ok(!trace.context?.includes('Alice'));
    const next = await service.event(event('one', 'question'));
    assert.equal(next.sessionId, first.sessionId);
    assert.equal(next.conversationId, first.conversationId);
    assert.equal(next.context, 'Bob');
    assert.deepEqual(calls, ['Alice', 'Bob']);
});

test('one automatic recall retries twice and retains only the last redacted error outside the prompt', async t => {
    const { service, event } = await setup(t);
    let attempts = 0;
    t.mock.method(service.cloud.searches, 'post', async () => Response.json({
        code: 50000 + ++attempts, message: 'temporary failure fixture-key ' + attempts
    }, { status: 503 }));
    const result = await service.event(event('one', 'question'));
    assert.equal(attempts, 3);
    assert.equal(result.retrieval?.status, 'UNAVAILABLE');
    assert.equal(result.retrieval?.error?.businessCode, 50003);
    assert.equal(result.retrieval?.error?.httpStatus, 503);
    assert.match(result.retrieval!.error!.message, /HTTP 503$/);
    assert.equal(result.context, '');
    assert.equal(result.retrieval?.content, '');
    assert.deepEqual((await service.event(event('one', 'question'))).retrieval, result.retrieval);
    assert.equal(attempts, 3);
});

test('unbinding while retrying prevents another cloud request', async t => {
    const { service, project, event } = await setup(t);
    let attempts = 0;
    t.mock.method(service.cloud.searches, 'post', async () => {
        attempts++;
        service.store.unbind(project.scopeId, 'space');
        return Response.json({ code: 503 }, { status: 503 });
    });
    const result = await service.event(event('one', 'question'));
    assert.equal(attempts, 1);
    assert.equal(result.context, '');
});

test('more than 200 concurrent turns can retrieve while completed results stay bounded', async t => {
    const { service, event } = await setup(t);
    const pending = Array.from({ length: 201 }, () => deferred<SearchResult>());
    let calls = 0;
    service.search = async () => pending[calls++].promise;
    const requests = pending.map((_, i) =>
        service.event({ ...event('one', 'question'), nativeSessionId: 'session-' + i }));
    try { await t.waitFor(() => assert.equal(calls, requests.length), { timeout: 10000 }); }
    finally { for (const request of pending.reverse()) request.resolve(found('MATCH')); }
    for (const result of await Promise.all(requests)) assert.equal(result.context, 'MATCH');
    assert.equal(service['turnRetrievals'].size, 200);
});

test('same-turn duplicates share one search and trace callbacks retain its result', async t => {
    const { service, event } = await setup(t), pending = deferred<SearchResult>();
    let calls = 0;
    service.search = async () => { calls++; return pending.promise; };
    const first = service.event(event('one', 'question'));
    await t.waitFor(() => assert.equal(calls, 1));
    const duplicate = service.event(event('one', 'question'));
    pending.resolve(found('MATCH'));
    const [a, b] = await Promise.all([first, duplicate]);
    assert.equal(calls, 1);
    assert.deepEqual(a.retrieval, b.retrieval);
    const trace = await service.event({ ...event('one'), event: 'trace-available' });
    assert.deepEqual(trace.retrieval, { status: 'FOUND', content: 'MATCH' });
    assert.match(trace.context, /MATCH/);
});

test('a new user turn refreshes search and empty, failed, or textless turns do not reuse prior content', async t => {
    const { service, event } = await setup(t), queries: string[] = [];
    service.search = async input => {
        queries.push(input.query!);
        return input.query === 'first' ? found('FIRST_MATCH') : input.query === 'empty' ? found('')
            : { ok: false, status: 'UNAVAILABLE', data: null, error: { message: 'offline' } };
    };
    const one = await service.event(event('one', 'first'));
    for (const [key, query] of [['two', 'empty'], ['three', 'failed'], ['four', undefined], ['five', '   ']] as const) {
        const result = await service.event(event(key, query));
        assert.notEqual(result.conversationId, one.conversationId);
        assert.doesNotMatch(result.context, /FIRST_MATCH|CACHED_OVERVIEW/);
        assert.equal(result.retrieval?.content ?? '', '');
    }
    assert.deepEqual(queries, ['first', 'empty', 'failed']);
});

test('a late response from an earlier user turn cannot replace the current turn', async t => {
    const { service, event } = await setup(t), pending = deferred<SearchResult>();
    let waiting = false;
    service.search = async input => { if (input.query === 'old') { waiting = true; return pending.promise; } return found('CURRENT_MATCH'); };
    const old = service.event(event('one', 'old'));
    await t.waitFor(() => assert.ok(waiting));
    const current = await service.event(event('two', 'new'));
    pending.resolve(found('STALE_MATCH'));
    assert.doesNotMatch((await old).context, /STALE_MATCH|CURRENT_MATCH/);
    const trace = await service.event({ ...event('two'), event: 'trace-available' });
    assert.deepEqual(trace.retrieval, current.retrieval);
});

for (const mutation of ['connection', 'binding'] as const) test(`a ${mutation} change discards late retrieval`, async t => {
    const { service, project, event } = await setup(t), pending = deferred<SearchResult>();
    let waiting = false;
    service.search = async () => { waiting = true; return pending.promise; };
    const result = service.event(event('one', 'question'));
    await t.waitFor(() => assert.ok(waiting));
    if (mutation === 'connection') service.configure({ baseUrl: 'https://changed.invalid/openmem/v1' });
    else service.store.bind(project.scopeId, 'another-space', service.config.value.baseUrl);
    pending.resolve(found('STALE_MATCH'));
    assert.doesNotMatch((await result).context, /STALE_MATCH|CACHED_OVERVIEW/);
    const trace = await service.event({ ...event('one'), event: 'trace-available' });
    assert.doesNotMatch(trace.context, /STALE_MATCH|CACHED_OVERVIEW/);
});

test('a cold current-turn trace and resume distinguish a missing retrieval cache', async t => {
    const { service, event } = await setup(t);
    service.search = async () => { throw new Error('a queryless observer must not search'); };
    const turn = await service.event(event('one'));
    const trace = await service.event({ ...event('one'), event: 'trace-available' });
    assert.equal(trace.conversationId, turn.conversationId);
    assert.equal(trace.retrievalMissing, true);
    const resume = await service.event({ ...event('one'), event: 'session-start' });
    assert.equal(resume.conversationId, turn.conversationId);
    assert.equal(resume.retrievalMissing, true);
});

test('a legitimate empty search is not a missing cache and is not searched again by observers', async t => {
    const { service, event } = await setup(t);
    let searches = 0;
    service.search = async () => { searches++; return found(''); };
    const turn = await service.event(event('one', 'question'));
    const trace = await service.event({ ...event('one'), event: 'trace-available' });
    assert.deepEqual(trace.retrieval, { status: 'EMPTY', content: '' });
    assert.equal(turn.retrievalMissing, undefined);
    assert.equal(trace.retrievalMissing, undefined);
    assert.equal(searches, 1);
});

test('repreparing the same native user restores a lost cache without creating another turn', async t => {
    const { service, event } = await setup(t);
    let searches = 0;
    service.search = async () => { searches++; return found('CURRENT_MEMORY'); };
    const first = await service.event(event('native-user-id', 'question'));
    const turns = service.store.row('SELECT count(*) n FROM turns')!.n;
    service['turnRetrievals'].clear();
    const cold = await service.event({ ...event('native-user-id'), event: 'trace-available' });
    assert.equal(cold.retrievalMissing, true);
    const restored = await service.event(event('native-user-id', 'question'));
    assert.equal(restored.conversationId, first.conversationId);
    assert.equal(service.store.row('SELECT count(*) n FROM turns')!.n, turns);
    assert.equal(restored.retrievalMissing, undefined);
    assert.match(restored.context, /CURRENT_MEMORY/);
    assert.equal(searches, 2);
});
