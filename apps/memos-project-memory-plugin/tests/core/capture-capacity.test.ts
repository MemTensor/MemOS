import { test } from 'node:test';
import assert from 'node:assert/strict';
import fs, { mkdtempSync, rmSync, truncateSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../helpers/configured-service.ts';
import { captureCapacity, CaptureCapacityError } from '../../src/storage/capture-capacity.ts';

test('database and WAL share the warning and stop thresholds; space is rechecked after recovery', t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-capacity-files-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const database = join(dir, 'fixture.sqlite');
    writeFileSync(database, '');
    assert.equal(captureCapacity(database).status, 'ok');
    writeFileSync(database + '-wal', '');
    truncateSync(database, 2 * 1024 ** 3 - 1);
    truncateSync(database + '-wal', 1);
    assert.equal(captureCapacity(database).status, 'warning');
    truncateSync(database + '-wal', 3 * 1024 ** 3 + 1);
    assert.equal(captureCapacity(database).status, 'stopped');
    truncateSync(database, 0);
    truncateSync(database + '-wal', 0);
    assert.equal(captureCapacity(database).status, 'ok');
});

test('low free space stops a small database and freeing space reopens capture', t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-capacity-free-'));
    t.after(() => rmSync(dir, { recursive: true, force: true }));
    const path = join(dir, 'fixture.sqlite');
    writeFileSync(path, '');
    const volume = fs.statfsSync(dir);
    let available = 512 * 1024 ** 2;
    t.mock.method(fs, 'statfsSync', () => ({ ...volume, bsize: 1, bavail: available }));
    assert.equal(captureCapacity(path).status, 'stopped');
    available++;
    assert.equal(captureCapacity(path).status, 'ok');
});

test('stopped storage rejects new capture, continues queue draining, and resumes on the next event', async t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-capacity-service-'));
    const service = new PluginService(dir, { home: dir, codexRoots: [] });
    t.after(async () => { await service.stop(); rmSync(dir, { recursive: true, force: true }); });
    service.configure({ apiKey: 'test' });
    service.store.bindProject('Project', dir, 'space', service.config.value.baseUrl, 'pi');
    const input = (key: string) => ({ agentType: 'pi', cwd: dir, nativeSessionId: 'session', event: 'turn-start' as const,
        turnKey: key, records: [{ sourceId: key, raw: {role: 'user', content: key, timestamp: new Date().toISOString()} }] });
    await service.event(input('before'));
    await service.event({ ...input('before'), event: 'turn-end', records: [] });
    const uploads: string[] = [];
    service.cloud.call = async (path: string) => {
        uploads.push(path);
        return (path === 'add/message' ? { success: true, task_id: 'task' } : { status: 'completed' }) as never;
    };
    const read = t.mock.method(service.store, 'captureCapacity', () => ({ status: 'stopped', bytes: 5 * 1024 ** 3, availableBytes: 1024 ** 3 }));
    await assert.rejects(service.event(input('during')), CaptureCapacityError);
    assert.equal(service.store.row("SELECT id FROM traces WHERE sourceId='during'"), undefined);
    assert.equal(service.state().captureCapacity.status, 'stopped');
    await service.sync();
    assert.ok(uploads.includes('add/message'));
    read.mock.restore();
    await service.event(input('after'));
    assert.ok(service.store.row("SELECT id FROM traces WHERE sourceId='after'"));
});
