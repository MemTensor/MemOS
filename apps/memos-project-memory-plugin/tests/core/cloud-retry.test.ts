import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Configuration } from '../../src/config/config.ts';
import { CloudClient } from '../../src/cloud/client.ts';

function setup(t: TestContext) {
    const directory = mkdtempSync(join(tmpdir(), 'pm-cloud-retry-'));
    const config = new Configuration(directory);
    Object.assign(config.value, { apiMode: 'engineering', baseUrl: 'https://fixture.invalid/', apiKey: 'fixture-secret' });
    t.after(() => rmSync(directory, { recursive: true, force: true }));
    return new CloudClient(config);
}

test('rate limiting exposes Retry-After seconds and HTTP dates without making upload uncertain', async t => {
    const client = setup(t);
    t.mock.timers.enable({ apis: ['Date'], now: new Date('2026-12-01T00:00:00Z') });
    let header = '23';
    t.mock.method(globalThis, 'fetch', async () => new Response('{"code":429}', { status: 429, headers: { 'Retry-After': header } }));
    const check = (delay: number | undefined) => assert.rejects(client.call('add/message', {}), (error: any) => {
        assert.equal(error.httpStatus, 429); assert.equal(error.uncertain, false); assert.equal(error.retryAfterMs, delay); return true;
    });
    await check(23000);
    header = new Date(Date.now() + 60000).toUTCString(); await check(60000);
    header = new Date(Date.now() - 60000).toUTCString(); await check(0);
    header = '999999999999999999999'; await check(7 * 24 * 60 * 60 * 1000);
    for (const value of ['invalid', '-3', '1.5', '']) { header = value; await check(undefined); }
});

test('non-rate-limit failures retain uncertainty and do not expose retry delays', async t => {
    const client = setup(t);
    t.mock.method(globalThis, 'fetch', async () => new Response('gateway failed', { status: 503, headers: { 'Retry-After': '60' } }));
    await assert.rejects(client.call('add/message', {}), (error: any) => {
        assert.equal(error.uncertain, true); assert.equal(error.retryAfterMs, undefined); return true;
    });
});

test('closing cloud client aborts active requests and rejects subsequent requests', async t => {
    const client = setup(t);
    let signal: AbortSignal | undefined;
    t.mock.method(globalThis, 'fetch', async (_url: string, options: RequestInit) => {
        signal = options.signal!;
        signal.throwIfAborted();
        await new Promise((_resolve, reject) => signal!.addEventListener('abort', () => reject(signal!.reason), { once: true }));
    });
    const request = client.call('add/message', {});
    assert.equal(signal?.aborted, false);
    client.close();
    assert.equal(signal?.aborted, true);
    await assert.rejects(request, (error: any) => { assert.equal(error.uncertain, true); return true; });
    await assert.rejects(client.call('get/status', {}));
});
