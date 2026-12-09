import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createServer } from 'node:http';
import { once } from 'node:events';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../../src/server/service.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { run, type Request } from '../../src/cli/run.ts';

test('space list uses the engineering cloud route and current Key through local server, independently of project bindings', async t => {
    const directory = mkdtempSync(join(tmpdir(), 'pm-space-list-cloud-'));
    const calls: { path: string; method: string; authorization?: string; body: unknown }[] = [];
    let code = 0;
    const cloud = createServer(async (req, res) => {
        let raw = ''; for await (const part of req) raw += part;
        calls.push({ path: req.url!, method: req.method!, authorization: req.headers.authorization, body: JSON.parse(raw || '{}') });
        res.setHeader('Content-Type', 'application/json');
        res.end(JSON.stringify({ code, data: [{ space_id: 'cloud-space', space_name: 'Cloud' }], ...(code ? { message: 'list failed' } : {}) }));
    });
    cloud.listen(0, '127.0.0.1'); await once(cloud, 'listening');
    const address = cloud.address(); assert.ok(address && typeof address !== 'string');
    const service = new PluginService(directory, { home: directory, codexRoots: [] });
    service.configure({ personalBaseUrl: `http://127.0.0.1:${address.port}/api/openmem/v1`, baseUrl: 'http://project.invalid/product', apiKey: 'old-fixture' });
    service.store.bindProject('Local', directory, 'local-space', service.config.value.baseUrl, 'qwen-code');
    service.configure({ apiKey: 'new-fixture' });
    const local = createLocalServer(service); local.listen(0, '127.0.0.1'); await once(local, 'listening');
    const localAddress = local.address(); assert.ok(localAddress && typeof localAddress !== 'string');
    t.after(async () => {
        await new Promise<void>(resolve => local.close(() => resolve())); await service.stop();
        await new Promise<void>(resolve => cloud.close(() => resolve())); rmSync(directory, { recursive: true, force: true });
    });
    const requests: string[] = [];
    const request: Request = async <T>(path: string, body: unknown) => {
        requests.push(path);
        return await fetch(`http://127.0.0.1:${localAddress.port}${path}`, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }).then(r => r.json()) as T;
    };
    for (const args of [['space', 'list']]) {
        const result = await run(args, request, {});
        assert.equal(result.ok, true, JSON.stringify(result));
        assert.deepEqual(result.data, { code: 0, data: [{ space_id: 'cloud-space', space_name: 'Cloud' }] });
    }
    assert.deepEqual(requests, ['/api/personal-memory']);
    assert.deepEqual(calls, [{ path: '/api/openmem/v1/list/space', method: 'POST', authorization: 'Token new-fixture', body: {} }]);
    code = 500;
    const failed = await run(['space', 'list'], request, {});
    assert.equal(failed.ok, false);
    assert.equal(failed.status, 'UNAVAILABLE');
    assert.equal(failed.data, null);
    const count = calls.length;
    assert.equal((await run(['space', 'list', '--unknown'], request, {})).ok, false);
    assert.equal((await run(['space', 'list', '--bound'], request, {})).status, 'INVALID_INPUT');
    assert.equal((await run(['space', 'list', '--all'], request, {})).status, 'INVALID_INPUT');
    assert.equal(calls.length, count);
});
