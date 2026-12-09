import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test, type TestContext } from 'node:test';
import { Configuration } from '../../src/config/config.ts';
import { CloudClient } from '../../src/cloud/client.ts';
import { PluginService } from '../helpers/configured-service.ts';

function deferred() {
    let resolve!: () => void;
    const promise = new Promise<void>(done => { resolve = done; });
    return { promise, resolve };
}

function directory(t: TestContext) {
    const path = mkdtempSync(join(tmpdir(), 'pm-cloud-capacity-'));
    t.after(() => rmSync(path, { recursive: true, force: true }));
    return path;
}

function searchData() {
    return { project_detail_list: { topics: [], decisions: [], experiences: [], timelines: [], episodes: [], messages: [] } };
}

test('direct probe and response body share the four cloud slots until completion', async t => {
    const config = new Configuration(directory(t));
    config.update({ apiKey: 'fixture' });
    const client = new CloudClient(config);
    const body = deferred();
    let started = 0;
    t.mock.method(globalThis, 'fetch', async () => {
        started++;
        return new Response(new ReadableStream({
            async start(controller) {
                await body.promise;
                controller.enqueue(new TextEncoder().encode(JSON.stringify({ code: 0, data: searchData() })));
                controller.close();
            },
        }));
    });
    const reads = Array.from({ length: 4 }, () => client.call('search/memory', {}));
    try {
        assert.equal(started, 4);
        const probe = await client.probe();
        assert.equal(probe.reachable, false);
        assert.match(probe.message, /繁忙/);
        assert.equal(started, 4);
    } finally {
        body.resolve();
        await Promise.all(reads);
    }
    await client.call('search/memory', {});
    assert.equal(started, 5);
});

test('a cold 20-Space project refresh leaves a slot for search and completes every bound space', async t => {
    const home = directory(t);
    const service = new PluginService(home, { home, codexRoots: [] });
    t.after(() => service.stop());
    service.configure({ apiKey: 'fixture' });
    const spaces = Array.from({ length: 20 }, (_, index) => 'space-' + index);
    for (const id of spaces) service.store.bindProject('Project', '/project', id, service.config.value.baseUrl, 'claude-code');
    const release = deferred();
    const started = deferred();
    const calls: string[] = [];
    let active = 0, peak = 0, search = 0;
    t.mock.method(globalThis, 'fetch', async (url: string, request: RequestInit) => {
        active++; peak = Math.max(peak, active);
        if (url.endsWith('get/memory')) {
            calls.push(JSON.parse(String(request.body)).space_id);
            started.resolve();
            await release.promise;
        } else search++;
        active--;
        return Response.json({ code: 0, data: url.endsWith('get/memory') ? { topic_detail_list: [] } : searchData() });
    });
    const refresh = service.event({ event: 'session-start', agentType: 'claude-code', cwd: '/project', nativeSessionId: 'session' });
    try {
        await started.promise;
        await service.cloud.call('search/memory', { query: 'test' });
        assert.equal(search, 1);
        assert.ok(peak <= 4, 'observed ' + peak + ' simultaneous cloud requests');
    } finally {
        release.resolve();
        await refresh;
    }
    assert.deepEqual(calls.sort(), spaces.sort());
});

test('a saturated cloud leaves deliveries unclaimed and rechecks binding before sending', async t => {
    const home = directory(t);
    const service = new PluginService(home, { home, codexRoots: [] });
    t.after(() => service.stop());
    service.configure({ apiKey: 'fixture' });
    const project = service.store.bindProject('Project', '/project', 'A', service.config.value.baseUrl, 'qwen-code');
    const event = { agentType: 'qwen-code', nativeSessionId: 'session', cwd: '/project', turnKey: 'turn' };
    await service.event({ ...event, event: 'turn-start', records: [{ sourceId: 'source', raw: { role: 'user', content: 'text', timestamp: new Date().toISOString() } }] });
    await service.event({ ...event, event: 'turn-end' });

    const release = deferred(), waiting = deferred();
    const nextRelease = service.cloud.nextRelease.bind(service.cloud);
    t.mock.method(service.cloud, 'nextRelease', () => { waiting.resolve(); return nextRelease(); });
    let uploads = 0;
    t.mock.method(globalThis, 'fetch', async (url: string) => {
        if (url.endsWith('add/message')) uploads++;
        await release.promise;
        return Response.json({ code: 0, data: searchData() });
    });
    const reads = Array.from({ length: 4 }, () => service.cloud.call('search/memory', {}));
    const flushing = service.sync();
    try {
        await waiting.promise;
        const row = service.store.row('SELECT status,attempts FROM batch_deliveries')!;
        assert.equal(row.status, 'pending');
        assert.equal(row.attempts, 0);
        service.store.unbind(project.scopeId, 'A');
    } finally {
        release.resolve();
        await Promise.all([...reads, flushing]);
    }
    assert.equal(uploads, 0);
});
