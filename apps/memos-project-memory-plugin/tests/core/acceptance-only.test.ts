import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../helpers/configured-service.ts';

function fixture(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'pm-acceptance-only-'));
    let service = new PluginService(home, { home, codexRoots: [] });
    t.after(() => { service.close(); rmSync(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture' });
    const project = service.store.bindProject('Project', '/project', 'space', service.config.value.baseUrl, 'qwen-code');
    const session = service.store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/project' });
    const calls: string[] = [];
    const mockCloud = () => {
        service.cloud.call = async <T>(endpoint: string): Promise<T> => {
            calls.push(endpoint);
            if (endpoint === 'get/status') throw new Error('Automatic extraction status queries are forbidden');
            assert.equal(endpoint, 'add/message');
            return { success: true, task_id: 'accepted-task', status: 'running' } as T;
        };
    };
    mockCloud();
    service.store.startTurn(session.id, 'turn');
    service.store.capture(session.id, [{ sourceId: 'message', raw: { role: 'user', content: '完整正文', timestamp: new Date(Date.now() + 1000).toISOString() } }]);
    service.store.finalizeTurn(session.id, 'turn');
    return { get service() { return service; }, project, calls,
        reopen() { service.close(); service = new PluginService(home, { home, codexRoots: [] }); mockCloud(); } };
}

test('successful acceptance is terminal locally, releases queue capacity and does not query extraction status', async t => {
    const f = fixture(t);
    await f.service.sync();
    const receipt = f.service.store.row('SELECT * FROM batch_deliveries')!;
    assert.equal(receipt.status, 'accepted');
    assert.equal(receipt.taskId, 'accepted-task');
    assert.equal(receipt.processingStatus, null);
    assert.equal(receipt.acceptanceUnknown, 0);
    assert.deepEqual(f.calls, ['add/message']);
    assert.deepEqual(f.service.deliveries.queueUsage(), { targets: 0, bytes: 0 });
    assert.equal(f.service.deliveries.nextRun(), undefined);
    assert.equal(f.service.deliveries.historyRunning(f.project.scopeId), false);
    await f.service.sync();
    f.reopen(); await f.service.sync();
    assert.deepEqual(f.calls, ['add/message']);
});

for (const status of ['processing-failed', 'pending']) test(`a legacy ${status} row with a confirmed receipt is not uploaded again`, async t => {
    const f = fixture(t); await f.service.sync();
    const receipt = f.service.store.row('SELECT * FROM batch_deliveries')!;
    const original = f.service.store.batches()[0]!.messages;
    f.service.deliveries.update(receipt, { status, processingStatus: status === 'pending' ? null : 'failed', error: 'legacy processing retry' });
    f.reopen(); await f.service.sync();
    const current = f.service.store.row('SELECT * FROM batch_deliveries')!;
    assert.equal(current.status, 'accepted');
    assert.equal(current.processingStatus, null);
    assert.equal(current.taskId, receipt.taskId);
    assert.equal(current.error, null);
    assert.deepEqual(f.service.store.batches()[0]!.messages, original);
    assert.deepEqual(f.calls, ['add/message']);
});

test('missing receipts and unknown acceptance remain protected under the acceptance-only policy', async t => {
    const f = fixture(t); f.service.deliveries.queueLive();
    const receipt = f.service.store.row('SELECT * FROM batch_deliveries')!;
    f.service.deliveries.update(receipt, { status: 'sending', attempts: 1 });
    f.service.deliveries.update(receipt, { status: 'blocked', error: 'unknown' });
    const before = f.service.store.rows('SELECT * FROM batch_deliveries');
    f.reopen(); await f.service.sync();
    assert.deepEqual(f.service.store.rows('SELECT * FROM batch_deliveries'), before);
    assert.deepEqual(f.calls, []);
});
