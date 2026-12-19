import test from 'node:test';
import assert from 'node:assert/strict';
import { once } from 'node:events';
import { createServer, type ServerResponse } from 'node:http';
import { mkdtemp, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService } from '../helpers/configured-service.ts';

const result = JSON.stringify({code: 0, data: {memory_detail_list: [],
    project_detail_list: {topics: [], decisions: [], experiences: [], timelines: [], episodes: [], messages: []}}});

test('20 project, MCP and personal searches share one limit and queued calls recheck access', async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-search-'));
    const held: ServerResponse[] = [], seen: string[] = [];
    const server = createServer(async (req, res) => {
        let body = '';
        for await (const chunk of req) body += chunk;
        seen.push(JSON.parse(body).query);
        if (seen.length <= 20) held.push(res);
        else res.end(result);
    });
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    const addr = server.address();
    assert.ok(addr && typeof addr !== 'string');
    const service = new PluginService(home, {home, codexRoots: []});
    t.after(async () => {
        await service.stop();
        server.closeAllConnections();
        server.close();
        await rm(home, {recursive: true, force: true});
    });
    service.configure({ baseUrl: 'http://127.0.0.1:' + addr.port, authMode: 'none' });
    const running = Array.from({length: 20}, (_, i) => i % 2
        ? service.cloud.callRaw('search/memory', {query: 'mcp-' + i})
        : service.cloud.call('search/memory', {query: 'auto-' + i}));
    try {
        await t.waitFor(() => assert.equal(held.length, 20), {timeout: 5000});
        const personal = service.personal.execute('search', {query: 'personal'});
        assert.equal(service.cloud.searches.backlogged, true);
        assert.equal(seen.length, 20);
        const abort = new AbortController();
        const cancelled = service.cloud.call('search/memory', {query: 'cancel'}, {}, {signal: abort.signal});
        abort.abort();
        await assert.rejects(cancelled, {name: 'AbortError'});
        await assert.rejects(service.cloud.call('search/memory', {query: 'expired'}, {}, {deadlineAt: Date.now() + 50}), {name: 'TimeoutError'});
        const revoked = assert.rejects(service.cloud.call('search/memory', {query: 'revoked'}, {}, {
            beforeSend: async () => { throw Error('revoked'); },
        }), /revoked/);
        const last = service.cloud.callRaw('search/memory', {query: 'mcp-last'});
        assert.equal(seen.length, 20);
        held[0]!.end(result);
        await Promise.all([revoked, last]);
        assert.equal((await personal).ok, true);
        assert.deepEqual(seen.slice(20), ['personal', 'mcp-last']);
        // The other 19 searches are still in flight. Reserve the last slot for a microtask.
        const reserved = service.cloud.searches.run(new AbortController().signal, async () => {});
        const changed = service.cloud.call('search/memory', {query: 'changed'});
        assert.equal(service.cloud.searches.backlogged, true);
        service.configure({apiKey: 'new-fixture-key'});
        await reserved;
        await assert.rejects(changed, /connection changed/);
        assert.equal(seen.length, 22);
    } finally {
        for (const res of held) if (!res.writableEnded) res.end(result);
        await Promise.all(running);
    }
});
