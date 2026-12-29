import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { once } from 'node:events';
import { Configuration } from '../../src/config/config.ts';
import { createLocalServer } from '../../src/server/http.ts';
import { PluginService, seedLegacyBatch } from '../helpers/configured-service.ts';

test('retired history and explicit sync HTTP endpoints cannot create work', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'pm-retired-history-http-'));
    const service = new PluginService(dir, { codexRoots: [] });
    const server = createLocalServer(service);
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    t.after(async () => {
        server.closeAllConnections();
        await new Promise<void>(resolve => server.close(() => resolve()));
        await service.stop(); await rm(dir, { recursive: true, force: true });
    });
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    const base = `http://127.0.0.1:${address.port}`;
    service.configure({ apiKey: 'fixture' });
    const { scopeId } = service.store.bindProject('P', '/project', 'S', service.config.value.baseUrl, 'qwen-code');
    const before = service.store.rows('SELECT * FROM auto_history_jobs');
    t.mock.method(service, 'sync', async () => assert.fail('retired endpoint reached the synchronization core'));
    for (const path of [`/api/projects/${encodeURIComponent(scopeId)}/history`, `/api/projects/${encodeURIComponent(scopeId)}/history/scan`, '/api/sync']) {
        const response = await fetch(base + path, { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        assert.equal(response.status, 404, path);
    }
    assert.deepEqual(service.store.rows('SELECT * FROM auto_history_jobs'), before);
    assert.equal(service.store.row('SELECT COUNT(*) n FROM batches')?.n, 0);
    assert.equal(service.store.row('SELECT COUNT(*) n FROM batch_deliveries')?.n, 0);
});

test('binding listing exposes bindings without history reads or task advancement', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'pm-binding-no-history-'));
    const service = new PluginService(dir, { codexRoots: [] });
    const server = createLocalServer(service);
    server.listen(0, '127.0.0.1'); await once(server, 'listening');
    t.after(async () => {
        server.closeAllConnections();
        await new Promise<void>(resolve => server.close(() => resolve()));
        await service.stop(); await rm(dir, { recursive: true, force: true });
    });
    service.configure({ apiKey: 'fixture' });
    const { scopeId } = service.store.bindProject('P', '/project', 'S', service.config.value.baseUrl, 'qwen-code');
    const original = service.history;
    Object.defineProperty(service, 'history', { value: new Proxy(original, {
        get(target, key) {
            if (key === 'close') return target.close.bind(target);
            assert.fail('binding listing read history: ' + String(key));
        },
    }) });
    const before = service.store.rows('SELECT * FROM auto_history_jobs');
    const address = server.address(); assert.ok(address && typeof address !== 'string');
    const response = await fetch(`http://127.0.0.1:${address.port}/api/bind`);
    assert.equal(response.status, 200);
    const bindings = await response.json() as Record<string, unknown>[];
    assert.equal(bindings.length, 1);
    assert.equal(bindings[0]!.id, scopeId);
    assert.equal(bindings[0]!.configured, true);
    assert.equal(Object.hasOwn(bindings[0]!, 'history'), false);
    assert.deepEqual(service.store.rows('SELECT * FROM auto_history_jobs'), before);
});

test('old confirmation settings are removed from disk and public config without changing automatic limits', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'pm-retired-history-config-'));
    t.after(() => rm(dir, { recursive: true, force: true }));
    const config = new Configuration(dir, { env: {}, home: dir });
    config.update({ historyLookback: { count: 2, unit: 'months' }, historyTurnLimit: 2400, uploadMaxTokens: 800 });
    await writeFile(config.path, JSON.stringify({ ...JSON.parse(await readFile(config.path, 'utf8')), historyUploadConfirmCount: 10 }));
    const reloaded = new Configuration(dir, { env: {}, home: dir });
    assert.equal(Object.hasOwn(reloaded.value, 'historyUploadConfirmCount'), false);
    assert.equal(Object.hasOwn(reloaded.public(), 'historyUploadConfirmCount'), false);
    assert.equal(Object.hasOwn(JSON.parse(await readFile(config.path, 'utf8')), 'historyUploadConfirmCount'), false);
    reloaded.update({ historyTurnLimit: 2400 });
    assert.equal(Object.hasOwn(JSON.parse(await readFile(config.path, 'utf8')), 'historyUploadConfirmCount'), false);
    assert.deepEqual(reloaded.value.historyLookback, { count: 2, unit: 'months' });
    assert.equal(reloaded.value.historyTurnLimit, 2400);
    assert.equal(reloaded.value.uploadMaxTokens, 800);
});

test('legacy manual snapshots become local-only idempotently without changing bodies, targets or receipts', async t => {
    const dir = await mkdtemp(join(tmpdir(), 'pm-retired-history-state-'));
    let service = new PluginService(dir, { codexRoots: [] });
    t.after(async () => { await service.stop(); await rm(dir, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture' });
    const { scopeId } = service.store.bindProject('P', '/project', 'S', service.config.value.baseUrl, 'qwen-code');
    const session = service.store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/project' });
    service.store.startTurn(session.id, 'turn');
    service.store.capture(session.id, [{ sourceId: 'source', raw: { role: 'user', content: 'local content', timestamp: new Date().toISOString() } }]);
    seedLegacyBatch(service.store, session.id, 'turn');
    const batch = service.store.batches()[0]!; assert.ok(batch);
    service.store.updateBatch(batch.id, { status: 'manual' });
    service.store.startTurn(session.id, 'sent-turn');
    service.store.capture(session.id, [{ sourceId: 'sent-source', raw: { role: 'user', content: 'already received', timestamp: new Date(Date.now() + 1000).toISOString() } }]);
    seedLegacyBatch(service.store, session.id, 'sent-turn');
    service.deliveries.queueLive();
    const accepted = service.deliveries.nextPending(); assert.ok(accepted);
    service.deliveries.update(accepted, { status: 'accepted', attempts: 1, taskId: 'retained-receipt' });
    const frozen = service.store.rows('SELECT id,messages,spaceIds,attempts,uploaded FROM batches');
    const traces = service.store.rows('SELECT * FROM traces');
    const receipts = service.store.rows('SELECT * FROM batch_deliveries');
    assert.equal(receipts.length, 1);
    assert.equal(receipts[0]!.taskId, 'retained-receipt');
    for (let restart = 0; restart < 2; restart++) {
        await service.stop(); service = new PluginService(dir, { codexRoots: [] });
        service.cloud.call = async () => assert.fail('a local-only legacy snapshot must not be uploaded');
        assert.equal(service.store.row('SELECT status FROM batches WHERE id=?', batch.id)?.status, 'local_only');
        assert.deepEqual(service.store.rows('SELECT id,messages,spaceIds,attempts,uploaded FROM batches'), frozen);
        assert.deepEqual(service.store.rows('SELECT * FROM traces'), traces);
        assert.deepEqual(service.store.rows('SELECT * FROM batch_deliveries'), receipts);
        await service.sync();
        assert.deepEqual(service.store.rows('SELECT * FROM batch_deliveries'), receipts);
        assert.deepEqual(service.store.binding(scopeId)?.spaceIds, ['S']);
    }
});
