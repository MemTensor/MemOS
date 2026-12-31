import assert from 'node:assert/strict';
import { once } from 'node:events';
import fs, { cp, mkdtemp, rename, rm, symlink, writeFile } from 'node:fs/promises';
import { syncBuiltinESMExports } from 'node:module';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import test, { type TestContext } from 'node:test';
import { pathToFileURL } from 'node:url';
import { InvalidViewerAsset, loadViewerAssets, viewerAssetInfo } from '../../src/runtime/viewer-assets.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { PluginService } from '../helpers/configured-service.ts';

async function fixture(t: TestContext, prepare?: (directory: string) => Promise<void>) {
    const dir = await mkdtemp(join(tmpdir(), 'viewer-availability-'));
    await cp(new URL('../../viewer', import.meta.url), join(dir, 'viewer'), { recursive: true });
    await prepare?.(dir);
    const service = new PluginService(dir);
    const server = createLocalServer(service, undefined, pathToFileURL(dir + '/'));
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    t.after(async () => {
        server.closeAllConnections();
        await new Promise<void>(resolve => server.close(() => resolve()));
        service.close();
        await rm(dir, { recursive: true, force: true });
    });
    const address = server.address();
    assert.ok(address && typeof address !== 'string');
    const get = (path: string, options?: RequestInit) => fetch('http://127.0.0.1:' + address.port + path, options);
    return { dir, service, server, get, health: async () => await (await get('/api/health')).json() as any };
}

test('Viewer serves one pinned release without touching disk after preload', async t => {
    const { dir, get, health } = await fixture(t, async root => {
        await writeFile(join(root, 'viewer', 'app.js'), '\n// pinned release', {flag:'a'});
    });
    const first = await get('/');
    assert.equal(first.status, 200);
    assert.match(first.headers.get('content-security-policy')!, /frame-ancestors 'none'/);
    const body = await first.text();
    const info = await health();
    assert.equal(info.capabilities?.viewer, 'ok');
    assert.equal(typeof info.instanceId, 'string');
    await rename(join(dir, 'viewer'), join(dir, 'inaccessible'));
    for (let i = 0; i < 20; i++) {
        const response = await get('/app.js');
        assert.equal(response.headers.get('x-memos-runtime-revision'), info.runtimeRevision);
        assert.match(await response.text(), /pinned release$/);
        assert.equal(await (await get('/')).text(), body);
    }
    assert.equal((await get('/release.json')).status, 404);
    assert.equal((await get('/', { headers: { Origin: 'https://example.invalid' } })).status, 403);
});

for (const fault of ['empty', 'missing', 'symlink', 'html-as-js', 'corrupt-manifest']) {
    test('Viewer falls back as a unit and keeps the local API ready on ' + fault, async t => {
        const { get, health } = await fixture(t, async dir => {
            const path = join(dir, 'viewer', 'app.js');
            if (fault === 'empty') await writeFile(join(dir, 'viewer', 'index.html'), '');
            if (fault === 'missing' || fault === 'symlink') await rm(path);
            if (fault === 'symlink') await symlink('view.js', path);
            if (fault === 'html-as-js') await writeFile(path, '<html>error</html>');
            if (fault === 'corrupt-manifest') await writeFile(join(dir, 'release.json'), JSON.stringify({viewer: {}}));
        });
        const page = await get('/');
        assert.equal(page.status, 503);
        assert.equal(page.headers.get('retry-after'), null);
        assert.match(await page.text(), /memos doctor/);
        assert.match(page.headers.get('content-security-policy')!, /frame-ancestors 'none'/);
        assert.equal((await get('/view.js')).status, 503);
        assert.equal((await get('/secret')).status, 404);
        const info = await health();
        assert.equal(info.state, 'ready');
        assert.equal(info.capabilities.viewer, 'unavailable');
        assert.equal((await get('/api/config')).status, 200);
    });
}

test('GET /api/bind returns the current bindings while project discovery is blocked', async t => {
    const { get, service } = await fixture(t);
    let calls = 0;
    let finish!: () => void;
    const pending = new Promise<void>(resolve => { finish = resolve; });
    service.projectNames.refresh = () => { calls++; return pending; };
    try {
        for (let i = 0; i < 3; i++) {
            const response = await get('/api/bind', { signal: AbortSignal.timeout(800) });
            assert.deepEqual(await response.json(), service.bindingState());
        }
        assert.equal(calls, 1);
    } finally { finish(); }
});

function stubScriptOpen(t: TestContext, dir: string, onOpen: () => Promise<void>) {
    const target = pathToFileURL(join(dir, 'viewer', 'app.js')).href;
    const open = fs.open;
    const mock = t.mock.method(fs, 'open', async (...args: Parameters<typeof open>) => {
        if (String(args[0]) === target) await onOpen();
        return open(...args);
    });
    syncBuiltinESMExports();
    t.after(() => { mock.mock.restore(); syncBuiltinESMExports(); });
}

for (const persistent of [false, true]) {
    test('concurrent Viewer requests share a retry after ' + (persistent ? 'persistent' : 'transient') + ' I/O failure', async t => {
        let reads = 0, failing = true;
        let release!: () => void;
        const first = new Promise<void>(resolve => { release = resolve; });
        const { get, health, server } = await fixture(t, async dir => {
            stubScriptOpen(t, dir, async () => {
                if (++reads === 1) await first;
                if (failing) throw Object.assign(new Error('access denied'), {code:'EACCES'});
            });
        });
        const requested = once(server, 'request');
        const initial = get('/');
        await requested;
        release();
        assert.equal((await initial).status, 503);
        assert.equal((await health()).capabilities.viewer, 'unavailable');
        assert.equal((await get('/unknown')).status, 404);
        assert.equal(reads, 1);
        failing = persistent;
        const responses = await Promise.all(['/', '/app.js', '/view.js', '/style.css'].map(path => get(path)));
        for (const response of responses) {
            assert.equal(response.status, persistent ? 503 : 200);
            assert.equal(response.headers.get('retry-after'), persistent ? '1' : null);
        }
        assert.equal((await health()).capabilities.viewer, persistent ? 'unavailable' : 'ok');
        assert.equal((await get('/')).status, persistent ? 503 : 200);
        assert.equal(reads, 2);
        if (persistent) {
            failing = false;
            const now = Date.now();
            t.mock.method(Date, 'now', () => now + 1000);
            assert.equal((await get('/')).status, 200);
            assert.equal(reads, 3);
        }
    });
}

test('a failed content check never starts another preload on the same release', async t => {
    let reads = 0;
    const { get } = await fixture(t, async dir => {
        await writeFile(join(dir, 'viewer', 'app.js'), '<html>error</html>');
        stubScriptOpen(t, dir, async () => { reads++; });
    });
    for (const path of ['/', '/app.js', '/view.js']) assert.equal((await get(path)).status, 503);
    assert.equal(reads, 1);
});

test('a stalled preload cannot overlap a retry and recovers only after the read settles', async t => {
    let reads = 0;
    let finish!: () => void;
    const pending = new Promise<void>(resolve => { finish = resolve; });
    const { get, health } = await fixture(t, async dir => {
        stubScriptOpen(t, dir, async () => { reads++; await pending; });
    });
    try {
        const first = get('/');
        assert.equal((await health()).state, 'ready');
        assert.equal((await first).status, 503);
        assert.equal((await health()).capabilities.viewer, 'unavailable');
        for (const path of ['/', '/app.js', '/view.js']) assert.equal((await get(path)).status, 503);
        assert.equal(reads, 1);
    } finally { finish(); }
    await t.waitFor(async () => assert.equal((await get('/')).status, 200));
    assert.equal((await health()).capabilities.viewer, 'ok');
    assert.equal(reads, 2);
});

test('release manifests detect a same-length change and reject a linked Viewer directory', async t => {
    const root = await mkdtemp(join(tmpdir(), 'viewer-release-'));
    t.after(() => rm(root, { recursive: true, force: true }));
    const url = pathToFileURL(root + '/');
    await cp(new URL('../../viewer', import.meta.url), join(root, 'viewer'), { recursive: true });
    await cp(new URL(import.meta.resolve('markdown-it/browser')), join(root, 'viewer', 'markdown-it.js'));
    const assets = await loadViewerAssets(url);
    await writeFile(join(root, 'release.json'), 'null');
    await assert.rejects(loadViewerAssets(url), InvalidViewerAsset);
    const viewer = Object.fromEntries([...assets].map(([name, content]) => [name, viewerAssetInfo(content)]));
    await writeFile(join(root, 'release.json'), JSON.stringify({ viewer }));
    assert.equal((await loadViewerAssets(url)).size, 7);
    await rename(join(root,'viewer','markdown-it.js'), join(root,'markdown-it.js'));
    await assert.rejects(loadViewerAssets(url), /ENOENT/);
    await rename(join(root,'markdown-it.js'), join(root,'viewer','markdown-it.js'));
    const file = join(root, 'viewer', 'style.css');
    const changed = Buffer.from(assets.get('style.css')!);
    changed[changed.length - 1] ^= 1;
    await writeFile(file, changed);
    await assert.rejects(loadViewerAssets(url), /Invalid Viewer asset: style.css/);
    await rename(join(root, 'viewer'), join(root, 'outside'));
    await symlink('outside', join(root, 'viewer'), 'dir');
    await assert.rejects(loadViewerAssets(url), /Invalid Viewer directory/);
});
