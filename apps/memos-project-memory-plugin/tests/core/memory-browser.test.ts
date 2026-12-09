import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer, type Server } from 'node:http';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { createLocalServer } from '../../src/server/http.ts';
import { PluginService } from '../helpers/configured-service.ts';
import { memoryPage } from '../../src/server/memory-browser.ts';

async function listen(server: Server) {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    return 'http://127.0.0.1:' + address.port;
}

test('memory browser forwards fresh account, topic and typed entry reads with independent pagination', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-memory-browser-'));
    const calls: { path: string; body: unknown }[] = [];
    let data: unknown;
    const cloud = createServer(async (req, res) => {
        let raw = '';
        for await (const part of req) raw += part;
        calls.push({ path: req.url!, body: JSON.parse(raw) });
        res.writeHead(200, { 'Content-Type': 'application/json' });
        res.end(JSON.stringify({ code: 0, data }));
    });
    const baseUrl = await listen(cloud);
    const service = new PluginService(directory, { home: directory, codexRoots: [] });
    service.configure({ baseUrl, apiKey: 'fixture' });
    const local = createLocalServer(service), localUrl = await listen(local);
    t.after(async () => {
        await new Promise<void>(resolve => local.close(() => resolve()));
        await service.stop();
        await new Promise<void>(resolve => cloud.close(() => resolve()));
        rmSync(directory, { recursive: true, force: true });
    });
    const get = (path: string) => fetch(localUrl + '/api/memories/' + path);
    const spaces = [{ space_id: 'space', space_name: 'Cloud' }];
    data = { list: spaces };
    assert.deepEqual(await (await get('spaces')).json(), { list: spaces });
    assert.deepEqual(calls.at(-1), { path: '/list/space', body: {} });

    const topic = { id: 'topic', topic_name: 'Topic' };
    data = { topic_detail_list: [topic], total: 2, current: 2, pages: 2, size: 1 };
    assert.deepEqual(await (await get('topics?space_id=space&page=2&size=1')).json(), data);
    assert.deepEqual(calls.at(-1), { path: '/get/memory', body: { space_id: 'space', page: 2, size: 1 } });
    data = { topic_detail_list: [], total: 0 };
    assert.deepEqual(await (await get('topics?space_id=space')).json(), { topic_detail_list: [], total: 0, current: 1, pages: 0, size: 10 });

    for (const type of ['decision', 'experience', 'timeline']) {
        const entries = [{ id: type, content: 'Content' }];
        data = { entry_detail_list: entries, total: 7 };
        assert.deepEqual(await (await get('entries?topic_id=topic&type=' + type + '&page=2&size=3')).json(), {
            entry_detail_list: entries, total: 7, current: 2, size: 3, pages: 3,
        });
        assert.deepEqual(calls.at(-1), { path: '/get/memory', body: { topic_id: 'topic', type, page: 2, size: 3 } });
    }

    const count = calls.length;
    for (const path of ['topics?space_id=', 'entries?type=decision', 'entries?topic_id=topic&type=unknown',
        'topics?space_id=s&page=-1', 'topics?space_id=s&size=1.5', 'topics?space_id=s&size=51'])
        assert.equal((await get(path)).status, 400);
    assert.equal(calls.length, count);

    data = { topic_detail_list: [], total: 0 };
    const invalid = await get('entries?topic_id=topic&type=decision');
    assert.equal(invalid.ok, false);
    assert.match((await invalid.json()).error, /分类条目列表/);
});

test('account topics projects only the requested global range and current-connection bindings', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-flat-topics-'));
    const service = new PluginService(directory, { home: directory, codexRoots: [] });
    t.after(async () => { await service.stop(); rmSync(directory, { recursive: true, force: true }); });
    const base = 'https://mock.invalid';
    service.configure({ baseUrl: base, apiKey: 'old' });
    service.store.bindProject('Previous', '/previous', 'b', base, 'codex-cli');
    service.configure({ apiKey: 'current' });
    service.store.bindProject('Current', '/current', 'b', base, 'codex-cli');
    service.store.bindProject('Current', '/current', 'b', base, 'qwen-code');
    service.store.bindProject('Second', '/second', 'b', base, 'codex-cli');

    const counts: Record<string, number> = { a: 4, b: 12, c: 1 };
    let reads: string[] = [];
    let switchAccount = false;
    service.personal.execute = async () => ({ ok: true, status: 'SUCCESS', error: null, data: {
        data: { list: ['c', 'b', 'a', 'b'].map(space_id => ({ space_id, space_name: space_id.toUpperCase() })) },
    } });
    service.cloud.call = async <T>(_endpoint: string, raw: unknown) => {
        const { space_id, page, size } = raw as { space_id: string; page: number; size: number };
        reads.push(space_id + ':' + page);
        const total = counts[space_id]!;
        if (switchAccount) service.configure({ apiKey: 'different-account' });
        return { total, topic_detail_list: Array.from({ length: Math.min(size, Math.max(0, total - (page - 1) * size)) }, (_, i) => ({
            id: space_id + ((page - 1) * size + i),
        })) } as T;
    };
    const topics = (page: number) => memoryPage(service, new URLSearchParams({ page: String(page), size: '3' }), 'topics');
    const second = await topics(2);
    assert.deepEqual(second, { total: 17, current: 2, size: 3, pages: 6, topic_detail_list: [
        { id: 'a3', space_id: 'a', space_name: 'A', project_roots: [] },
        { id: 'b0', space_id: 'b', space_name: 'B', project_roots: ['/current', '/second'] },
        { id: 'b1', space_id: 'b', space_name: 'B', project_roots: ['/current', '/second'] },
    ] });
    assert.deepEqual(reads, ['a:1', 'a:2', 'b:1', 'c:1']);
    reads = [];
    const fourth = await topics(4);
    assert.deepEqual((fourth.topic_detail_list as { id: string }[]).map(t => t.id), ['b5', 'b6', 'b7']);
    assert.deepEqual(reads, ['a:1', 'b:1', 'b:2', 'b:3', 'c:1']);
    switchAccount = true;
    await assert.rejects(topics(1), /云连接配置已变更/);
});
