import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdtemp, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { accountSpaces, PluginService } from '../helpers/configured-service.ts';
import type { AgentEvent } from '../../src/adapters/types.ts';

function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>(done => { resolve = done; });
    return { promise, resolve };
}
const topics = (text: string) => ({ topic_detail_list: text ? [{ id: 'topic', topic_summary: text }] : [] });

async function setup(t: TestContext, agentType = 'qwen-code') {
    const home = await mkdtemp(join(tmpdir(), 'pm-overview-start-'));
    const service = new PluginService(join(home, 'data'), { home, codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-key' }); accountSpaces(service, 'A','B');
    const project = service.store.bindProject('Project', '/fixture/project', 'A', service.config.value.baseUrl, agentType);
    const event: AgentEvent = { agentType, nativeSessionId: 'native', cwd: '/fixture/project', event: 'session-start' };
    const save = (space: string, content: string) => {
        const binding = service.store.row('SELECT boundAt FROM bindings WHERE objectId=? AND spaceId=?', project.scopeId, space)!;
        assert.ok(service.store.saveProjectOverview(project.scopeId, service.store.connectionId(), space, String(binding.boundAt), content));
    };
    return { service, project, event, save };
}

for (const agent of ['qwen-code', 'deepseek-harness', 'prime-agent']) test(`${agent} startup refreshes even a fresh cache on every opening`, async t => {
    const { service, project, event, save } = await setup(t, agent);
    save('A', '- old overview');
    let calls = 0;
    service.cloud.call = async (endpoint, input) => {
        assert.equal(endpoint, 'get/memory');
        assert.deepEqual(input, { space_id: 'A', page: 1, size: 10 });
        return topics('fresh ' + ++calls) as any;
    };
    for (let i = 1; i <= 2; i++) {
        const result = await service.event(event);
        assert.equal(calls, i);
        assert.match(result.overview, new RegExp('fresh ' + i));
        assert.match(result.context, new RegExp('fresh ' + i));
        assert.equal(service.store.projectOverviewContent(project.scopeId), '- fresh ' + i);
        assert.ok(service.store.projectOverview(project.scopeId, 'A')!.fetchedAt);
    }
    assert.equal(service.store.row('SELECT count(*) n FROM turns')!.n, 0, 'opening is not a user turn');
});

test('startup merges each successful Space with failed Spaces retained from cache', async t => {
    const { service, project, event, save } = await setup(t);
    service.store.bind(project.scopeId, 'B', service.config.value.baseUrl);
    save('A', '- stale A'); save('B', '- stale B');
    const beforeA = service.store.projectOverview(project.scopeId, 'A');
    service.cloud.call = async (_endpoint, input) => {
        if ((input as any).space_id === 'A') throw new Error('fixture offline');
        return topics('fresh B') as any;
    };
    const result = await service.event(event);
    assert.match(result.overview, /stale A/);
    assert.match(result.overview, /fresh B/);
    assert.doesNotMatch(result.overview, /stale B/);
    assert.deepEqual(service.store.projectOverview(project.scopeId, 'A'), beforeA);
    assert.ok(service.store.row("SELECT 1 FROM diagnostics WHERE message LIKE '%fixture offline%'"));
});

test('a successful empty overview replaces stale cache and updates fetchedAt', async t => {
    const { service, project, event, save } = await setup(t);
    save('A', '- stale');
    service.store.db.prepare('UPDATE project_overviews SET fetchedAt=?').run('2020-01-01T00:00:00.000Z');
    service.cloud.call = async () => topics('') as any;
    const result = await service.event(event);
    assert.equal(result.overview, '');
    assert.equal(service.store.projectOverview(project.scopeId, 'A')!.content, '');
    assert.notEqual(service.store.projectOverview(project.scopeId, 'A')!.fetchedAt, '2020-01-01T00:00:00.000Z');
});

test('failed startup without a successful cache returns no overview', async t => {
    const { service, project, event } = await setup(t);
    service.cloud.call = async () => { throw new Error('fixture offline'); };
    assert.equal((await service.event(event)).overview, '');
    assert.deepEqual(service.store.projectOverview(project.scopeId, 'A'), { content: null, fetchedAt: null });
});

test('a malformed cloud overview keeps the successful cache intact', async t => {
    const { service, project, event, save } = await setup(t);
    save('A', '- cached');
    const before = service.store.projectOverview(project.scopeId, 'A');
    service.cloud.call = async () => ({}) as any;
    assert.match((await service.event(event)).overview, /cached/);
    assert.deepEqual(service.store.projectOverview(project.scopeId, 'A'), before);
});

test('upstream deadline bounds waiting and late cloud success cannot overwrite fallback', async t => {
    const { service, project, event, save } = await setup(t), response = deferred<any>();
    save('A', '- cached');
    const before = service.store.projectOverview(project.scopeId, 'A');
    let calls = 0;
    service.cloud.call = async () => { calls++; return response.promise; };
    const startedAt = Date.now();
    const pending = service.event({ ...event, deadlineAt: startedAt + 100 });
    await t.waitFor(() => assert.equal(calls, 1));
    const result = await pending;
    assert.match(result.overview, /cached/);
    assert.ok(Date.now() - startedAt < 1000, 'shorter upstream budget must take precedence');
    response.resolve(topics('too late'));
    await new Promise<void>(resolve => setImmediate(resolve));
    assert.deepEqual(service.store.projectOverview(project.scopeId, 'A'), before);
});

test('cloud slot waiting is included in the startup deadline', async t => {
    const { service, project, event, save } = await setup(t), released = deferred<void>();
    save('A', '- cached');
    let slots = 0, calls = 0;
    Object.defineProperty(service.cloud, 'freeRequests', { get: () => slots });
    service.cloud.nextRelease = () => released.promise;
    service.cloud.call = async () => { calls++; return topics('unexpected') as any; };
    const result = await service.event({ ...event, deadlineAt: Date.now() + 100 });
    assert.match(result.overview, /cached/);
    slots = 4; released.resolve();
    await new Promise<void>(resolve => setImmediate(resolve));
    assert.equal(calls, 0, 'expired queue entry must not start cloud I/O');
    assert.equal(service.store.projectOverviewContent(project.scopeId), '- cached');
});

test('concurrent session openings share in-flight refresh for the same binding', async t => {
    const { service, event } = await setup(t), response = deferred<any>();
    let calls = 0;
    service.cloud.call = async () => { calls++; return response.promise; };
    const first = service.event(event);
    await t.waitFor(() => assert.equal(calls, 1));
    const second = service.event({ ...event, nativeSessionId: 'other' });
    await new Promise<void>(resolve => setImmediate(resolve));
    response.resolve(topics('shared'));
    const results = await Promise.all([first, second]);
    assert.equal(calls, 1);
    for (const result of results) assert.match(result.overview, /shared/);
});

for (const mutation of ['unbind', 'connection'] as const) test(`${mutation} during refresh discards late overview`, async t => {
    const { service, project, event, save } = await setup(t), response = deferred<any>();
    save('A', '- cached');
    let waiting = false;
    service.cloud.call = async () => { waiting = true; return response.promise; };
    const pending = service.event(event);
    await t.waitFor(() => assert.ok(waiting));
    if (mutation === 'unbind') service.store.unbind(project.scopeId, 'A');
    else service.configure({ baseUrl: 'https://changed.invalid/openmem/v1' });
    response.resolve(topics('invalid late result'));
    assert.doesNotMatch((await pending).overview, /cached|invalid late result/);
    const rows = service.store.rows('SELECT content FROM project_overviews');
    assert.ok(rows.every(row => !String(row.content).includes('invalid late result')));
});

test('real cloud I/O is aborted within the two-second startup budget', { timeout: 6000 }, async t => {
    const { service, event } = await setup(t);
    const requested = deferred<void>(), disconnected = deferred<void>();
    const server = createServer(async (req, res) => {
        for await (const _part of req) { /* Consume the request, leave response pending. */ }
        res.on('close', () => disconnected.resolve());
        requested.resolve();
    });
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    t.after(async () => { server.closeAllConnections(); await new Promise<void>(resolve => server.close(() => resolve())); });
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    service.configure({ baseUrl: `http://127.0.0.1:${address.port}/api/openmem/v1` });
    // Bind under the test connection, rather than reusing a binding owned by the old connection.
    const project = service.store.bindProject('HTTP Project', '/fixture/http-project', 'A', service.config.value.baseUrl, event.agentType);
    const binding = service.store.row('SELECT boundAt FROM bindings WHERE objectId=?', project.scopeId)!;
    service.store.saveProjectOverview(project.scopeId, service.store.connectionId(), 'A', String(binding.boundAt), '- cached HTTP');
    const startedAt = Date.now();
    const pending = service.event({ ...event, cwd: '/fixture/http-project' });
    await requested.promise;
    assert.match((await pending).overview, /cached HTTP/);
    const elapsed = Date.now() - startedAt;
    assert.ok(elapsed >= 1800 && elapsed < 3500, `startup took ${elapsed}ms`);
    await disconnected.promise;
});
