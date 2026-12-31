import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Worker } from 'node:worker_threads';
import { PluginService } from '../helpers/configured-service.ts';
import { createLocalServer } from '../../src/server/http.ts';

async function fixture(t: TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-viewer-reading-'));
    const service = new PluginService(directory, { codexRoots: [] });
    const server = createLocalServer(service);
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    t.after(async () => {
        server.closeAllConnections();
        await new Promise<void>(resolve => server.close(() => resolve()));
        await service.stop();
        rmSync(directory, { recursive: true, force: true });
    });
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const project = service.store.bindProject('Viewer', directory, 'space', service.config.value.baseUrl, 'deepseek-harness');
    const session = service.store.registerSession({ agentType: 'deepseek-harness', cwd: directory, nativeSessionId: 'viewer-session', title: 'Saved title', titleRevision: 1 });
    return { service, base: `http://127.0.0.1:${address.port}`, session, project };
}

test('Viewer reads saved titles while background title discovery is unfinished', async t => {
    const { service, base, session, project } = await fixture(t);
    let release!: () => void;
    const held = new Promise<void>(resolve => { release = resolve; });
    t.mock.method(service, 'refreshSessionTitles', async () => {
        await held;
        service.store.setSessionTitle(session.id, 'Refreshed title', 2);
    });
    const refresh = service.refreshSessionTitles();
    try {
        for (const path of ['/api/session-index', '/api/overview', `/api/sessions?projectId=${project.id}`, `/api/sessions/${session.id}`, '/api/state']) {
            const response = await fetch(base + path, { signal: AbortSignal.timeout(2000) });
            assert.equal(response.status, 200, path);
            const body = await response.json() as any;
            const saved = body.session ?? body.sessions.find((item: any) => item.id === session.id);
            assert.equal(saved.title, 'Saved title', path);
        }
    } finally { release(); await refresh; }
    const index = await (await fetch(base + '/api/session-index')).json() as any;
    assert.equal(index.sessions[0].title, 'Refreshed title');
});

test('Viewer removes only sessions whose last visible turn expired, before counting and paging', async t => {
    const { service, base, session, project } = await fixture(t);
    const { store } = service;
    const create = (nativeSessionId: string) => store.registerSession({ agentType: session.agentType, cwd: session.cwd, nativeSessionId });
    const partial = create('partly-expired'), fresh = create('just-created');
    const add = (id: string, key: string, old = false) => {
        const turn = store.startTurn(id, key);
        store.db.prepare("INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,'{}',?,?)")
            .run(id, String(turn.id), key, JSON.stringify({role:'user', content:key}), old ? '2001-01-01T00:00:00.000Z' : new Date().toISOString());
    };
    add(session.id, 'removed', true);
    add(partial.id, 'old', true);
    add(partial.id, 'kept');
    store.db.prepare('INSERT INTO expired_trace_sources(agentType,nativeSessionId,sourceHash) VALUES(?,?,?)').run('pi', fresh.nativeSessionId, 'other-agent');
    const get = async (path: string) => {
        const response = await fetch(base + path);
        assert.equal(response.status, 200);
        return await response.json() as any;
    };
    const version = (await get('/api/health')).traceExpiryRevision;
    assert.equal((await get('/api/session-index')).sessions.length, 3, 'age alone must not hide a session');
    assert.equal(store.expireLiveTraces(service.deliveries), 2);
    const index = await get('/api/session-index');
    assert.deepEqual(index.sessions.map((s: any) => s.id).sort(), [partial.id, fresh.id].sort());
    assert.equal(index.sessions.find((s: any) => s.id === partial.id).turnCount, 1);
    const overview = await get('/api/overview');
    assert.equal(overview.counts.sessions, 2);
    assert.ok(!overview.recent.includes(session.id));
    const pages = await Promise.all([1,2].map(page => get('/api/sessions?projectId=' + project.id + '&page=' + page + '&size=1')));
    assert.deepEqual(pages.map(page => page.total), [2,2]);
    assert.deepEqual(pages.map(page => page.sessions[0].id).sort(), [fresh.id,partial.id].sort());
    assert.ok(store.session(session.id));
    assert.ok(service.state().sessions.some(s => s.id === session.id));
    const detail = await get('/api/sessions/' + session.id + '?unit=turn&view=compact');
    assert.equal(detail.tracesExpired, true, 'detail opened from an old list must report expiry');
    const next = (await get('/api/health')).traceExpiryRevision;
    assert.ok(next > version);
    assert.equal(store.expireLiveTraces(service.deliveries), 0);
    assert.equal((await get('/api/health')).traceExpiryRevision, next);
    add(session.id, 'new-turn');
    assert.equal((await service.sessionIndex()).sessions.find(s => s.id === session.id)?.turnCount, 1);
});

test('overview ranks the ten most recently updated visible sessions and keeps full counts', async t => {
    const { service, session, project } = await fixture(t);
    const updateCreated = service.store.db.prepare('UPDATE sessions SET createdAt=? WHERE id=?');
    const sessions = [session, ...Array.from({ length: 11 }, (_, i) => service.store.registerSession({
        agentType: session.agentType, cwd: session.cwd, nativeSessionId: 'recent-' + i,
    }))];
    sessions.forEach((item, i) => updateCreated.run(new Date(Date.UTC(2026, 0, i + 1)).toISOString(), item.id));
    const latest = '2026-02-01T00:00:00.000Z';
    service.store.db.prepare('INSERT INTO traces(sessionId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?)')
        .run(session.id, 'new-turn', '{}', '{"role":"user","content":"question"}', latest);
    t.mock.method(service, 'visibleSession', (id: string) => id !== sessions.at(-1)!.id);

    const overview = await service.viewerOverview();
    assert.equal(overview.counts.sessions, 11);
    assert.deepEqual(overview.recent, [session.id, ...sessions.slice(2, 11).reverse().map(item => item.id)]);
    const first = overview.sessions.find(item => item.id === overview.recent[0])!;
    assert.equal(first.updatedAt, latest);
    assert.equal(first.turnCount, 1);
    assert.equal(first.projectId, project.id);
    assert.partialDeepStrictEqual(overview.projects, [{ id: first.projectId, name: 'Viewer' }]);
});

test('compact turn pages are opt-in and use the same session visibility check', async t => {
    const { service, session, base } = await fixture(t);
    const message = { role: 'user', content: 'question', chat_time: new Date().toISOString() };
    service.store.db.prepare('INSERT INTO traces(sessionId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?)')
        .run(session.id, 'first', '{}', JSON.stringify(message), message.chat_time);
    const url = base + '/api/sessions/' + session.id + '?unit=turn&size=10';
    const full = await (await fetch(url)).json() as any;
    assert.deepEqual(full.traces[0].message, message);
    assert.ok(full.batches && full.recalls && full.turns);
    const compact = await (await fetch(url + '&view=compact')).json() as any;
    assert.deepEqual(compact.groups[0].traces[0].message, full.traces[0].message);
    assert.deepEqual(Object.keys(compact).sort(), ['groups', 'page', 'session', 'size', 'total']);
    t.mock.method(service, 'visibleSession', () => false);
    assert.equal((await fetch(url + '&view=compact')).status, 404);
});

test('Viewer list queries run off the service thread, share concurrent reads, and read fresh data next time', async t => {
    const { service, session, project } = await fixture(t);
    const expected = service.store.orderedSessions();
    t.mock.method(service.store, 'orderedSessions', () => { throw new Error('List query blocked the service thread'); });
    const first = await service.sessionPage(project.id, 1, 20);
    assert.deepEqual(first?.sessions, expected);
    const worker = (service as unknown as { viewerReader: Worker }).viewerReader;
    const calls = t.mock.method(worker, 'postMessage');
    const [index, page, overview] = await Promise.all([service.sessionIndex(), service.sessionPage(project.id, 1, 20), service.viewerOverview()]);
    assert.equal(calls.mock.callCount(), 1);
    assert.equal(index.sessions[0]!.id, session.id);
    assert.deepEqual(page?.sessions, expected);
    assert.equal(overview.counts.sessions, 1);
    service.store.setSessionTitle(session.id, 'New title', 2);
    assert.equal((await service.sessionIndex()).sessions[0]!.title, 'New title');
    assert.equal(calls.mock.callCount(), 2);
});

test('Viewer read failures and worker exit reject pending reads and allow a later retry', async t => {
    const { service, session } = await fixture(t);
    service.store.db.exec('ALTER TABLE traces RENAME TO unavailable_traces');
    await assert.rejects(service.sessionIndex(), /traces/);
    service.store.db.exec('ALTER TABLE unavailable_traces RENAME TO traces');
    assert.equal((await service.sessionIndex()).sessions[0]!.id, session.id);
    const reader = (service as unknown as { viewerReader: Worker }).viewerReader;
    t.mock.method(reader, 'postMessage', () => {});
    const pending = service.sessionIndex();
    const rejected = assert.rejects(pending, /reader.*exit/i);
    await reader.terminate();
    await rejected;
    assert.equal((await service.sessionIndex()).sessions[0]!.id, session.id);
});

test('Stopping the service settles an in-flight Viewer read and prevents reader restart', async t => {
    const { service } = await fixture(t);
    const pending = service.sessionIndex();
    const rejected = assert.rejects(pending, /reader.*exit|closed/i);
    await service.stop();
    await rejected;
    await assert.rejects(service.sessionIndex(), /closed/i);
});

test('Graceful shutdown lets an accepted Viewer request finish before closing its reader', async t => {
    const { service, session } = await fixture(t);
    const pending = service.sessionIndex();
    const stopped = service.stop(pending, true);
    assert.equal((await pending).sessions[0]!.id, session.id);
    await stopped;
    await assert.rejects(service.sessionIndex(), /closed/i);
});
