import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { request } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test, type TestContext } from 'node:test';
import { createLocalServer } from '../../src/server/http.ts';
import { PluginService } from '../../src/server/service.ts';
import { CaptureCapacityError } from '../../src/storage/capture-capacity.ts';

async function fixture(t: TestContext) {
    const dir = mkdtempSync(join(tmpdir(), 'pm-http-capacity-'));
    const service = new PluginService(dir);
    const server = createLocalServer(service);
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    t.after(async () => {
        server.closeAllConnections();
        await new Promise<void>(resolve => server.close(() => resolve()));
        service.close();
        rmSync(dir, { recursive: true });
    });
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const base = 'http://127.0.0.1:' + address.port;
    const post = (path: string, body = '{}') => fetch(base + path, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body,
    });
    return { service, server, base, post };
}

test('2 MiB is inclusive; declared and chunked oversized bodies never reach the handler', async t => {
    const { service, base, post } = await fixture(t);
    const calls = t.mock.method(service, 'event', () => ({}));
    const max = 2 * 1024 * 1024;
    const exact = JSON.stringify({ text: 'x'.repeat(max - 11) });
    assert.equal(Buffer.byteLength(exact), max);
    assert.equal((await post('/api/events', exact)).status, 200);
    const oversized = exact + ' ';
    assert.equal((await post('/api/events', oversized)).status, 413);
    const status = await new Promise<number | undefined>((resolve, reject) => {
        const req = request(base + '/api/events', {
            method: 'POST', headers: { 'content-type': 'application/json', 'transfer-encoding': 'chunked' },
        }, res => { res.resume(); resolve(res.statusCode); });
        req.setTimeout(3000, () => req.destroy(new Error('等待超限响应超时')));
        req.on('error', reject);
        req.write(exact);
        req.write(' '); // The server must decide before the final chunk arrives.
    });
    assert.equal(status, 413);
    assert.equal(calls.mock.callCount(), 1);
    assert.equal((await post('/api/events')).status, 200);
});

test('an early 413 reaches a sender that continues writing a declared oversized request', async t => {
    const { base, server } = await fixture(t);
    const body = Buffer.alloc(2 * 1024 * 1024 + 1);
    const observed = once(server, 'request');
    const req = request(base + '/api/events', {
        method: 'POST', headers: { 'content-type': 'application/json', 'content-length': body.length },
    });
    t.after(() => req.destroy());
    const response = once(req, 'response');
    req.flushHeaders();
    const [incoming] = await observed;
    const complete = new Promise<boolean>(resolve => {
        incoming.once('end', () => resolve(true));
        incoming.once('close', () => resolve(incoming.complete));
    });
    const [res] = await response;
    res.resume();
    assert.equal(res.statusCode, 413);
    req.end(body);
    assert.equal(await complete, true);
});

test('sixteen business requests including a reserved hook slot leave GET health responsive and recover after drain', async t => {
    const { service, base, post } = await fixture(t);
    let release!: () => void;
    const held = new Promise<void>(resolve => { release = resolve; });
    let started!: () => void;
    const allStarted = new Promise<void>(resolve => { started = resolve; });
    let requests = 0;
    t.mock.method(service, 'search', async () => {
        if (++requests === 15) started();
        await held;
        return {};
    });
    let gotEvent!: () => void;
    const eventStarted = new Promise<void>(resolve => { gotEvent = resolve; });
    t.mock.method(service, 'event', async () => { gotEvent(); await held; return {}; });
    const pending = Array.from({ length: 15 }, () => post('/api/search'));
    try {
        await Promise.race([allStarted, ...pending]);
        assert.equal(requests, 15);
        const extra = await fetch(base + '/api/config');
        assert.equal(extra.status, 503);
        assert.ok(Number(extra.headers.get('retry-after')) > 0);
        const hook = post('/api/events');
        pending.push(hook);
        await Promise.race([eventStarted, hook.then(response => assert.equal(response.status, 200))]);
        assert.equal((await fetch(base + '/api/activation')).status, 503);
        assert.equal((await fetch(base + '/api/health')).status, 200);
    } finally {
        release();
        await Promise.all(pending);
    }
    assert.equal((await fetch(base + '/api/config')).status, 200);
});

test('aborting a partially read body releases its slot and leaves diagnostics unchanged', async t => {
    const { service, server, base, post } = await fixture(t);
    let release!: () => void, markStarted!: () => void;
    const held = new Promise<void>(resolve => { release = resolve; });
    const allStarted = new Promise<void>(resolve => { markStarted = resolve; });
    let requests = 0;
    t.mock.method(service, 'event', async () => {
        if (++requests === 15) markStarted();
        await held;
        return {};
    });
    const pending = Array.from({ length: 15 }, () => post('/api/events'));
    try {
        await Promise.race([allStarted, ...pending]);
        assert.equal(requests, 15);
        const seen = once(server, 'request');
        const partial = request(base + '/api/events', { method: 'POST', headers: { 'content-type': 'application/json' } });
        partial.on('error', () => {});
        partial.write('{');
        const [incoming] = await seen;
        assert.equal((await fetch(base + '/api/activation')).status, 503);
        const closed = new Promise<void>(resolve => incoming.once('close', resolve));
        partial.destroy();
        await closed;
        assert.equal((await fetch(base + '/api/config')).status, 200);
        assert.equal(service.store.rows('SELECT id FROM diagnostics').length, 0);
    } finally {
        release();
        await Promise.all(pending);
    }
});

test('capture paused by storage pressure returns 507 without writing a diagnostic', async t => {
    const { service, post } = await fixture(t);
    t.mock.method(service, 'event', () => { throw new CaptureCapacityError(); });
    const response = await post('/api/events');
    assert.equal(response.status, 507);
    assert.ok((await response.json() as { error: string }).error);
    assert.equal(service.store.rows('SELECT id FROM diagnostics').length, 0);
});
