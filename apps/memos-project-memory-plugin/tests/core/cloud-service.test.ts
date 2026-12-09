import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../helpers/configured-service.ts';

function setup(t: { after: (fn: () => void) => void }) {
    const home = mkdtempSync(join(tmpdir(), 'pm-cloud-service-'));
    const service = new PluginService(home, { home, codexRoots: [] });
    t.after(() => { service.close(); rmSync(home, { recursive: true, force: true }); });
    service.configure({ authMode: 'none', baseUrl: 'http://localhost:9801/openmem/v1' });
    return service;
}
for (const status of ['running', 'completed', 'failed'])
test(`a valid acceptance receipt is sufficient even when downstream reports ${status}`, async t => {
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
    const service = setup(t), calls: string[] = [];
    service.cloud.call = async (endpoint) => {
        calls.push(endpoint);
        if (endpoint === 'get/memory') return { topic_detail_list: [] } as any;
        if (endpoint === 'get/status') throw new Error('Unexpected automatic task status query');
        return { success: true, task_id: 'task', status } as any;
    };
    const project = service.store.bindProject('Project', '/fixture/project', 'space', service.config.value.baseUrl, 'qwen-code');
    const event = { agentType: 'qwen-code', nativeSessionId: 'session', cwd: '/fixture/project', turnKey: 'turn' };
    await service.event({ ...event, event: 'turn-start', records: [{ sourceId: 'user', raw: { role: 'user', content: 'fixture task', timestamp: new Date().toISOString() } }] });
    await service.event({ ...event, event: 'turn-end' });
    await service.sync();
    const receipt = service.store.row('SELECT * FROM batch_deliveries')!;
    assert.equal(receipt.status, 'accepted');
    assert.equal(receipt.processingStatus, null);
    assert.equal(receipt.taskId, 'task');
    assert.equal(service.deliveries.historyPending(project.scopeId, [{ nativeSessionId: 'session', sourceId: 'user' }]), 0);
    assert.deepEqual(service.deliveries.queueUsage(), {targets:0,bytes:0});
    assert.equal(service.deliveries.nextRun(), undefined);
    t.mock.timers.tick(60000); await service.sync();
    assert.equal(calls.filter(endpoint => endpoint === 'get/status').length, 0);
    assert.equal(calls.filter(endpoint => endpoint === 'add/message').length, 1);
});
test('switching away closes capture and switching back starts a new window without admitting the gap', async t => {
    const service = setup(t);
    const project = service.store.bindProject('Project', '/fixture/project', 'space', service.config.value.baseUrl, 'qwen-code');
    service.configure({ baseUrl: 'http://localhost:9801/other/openmem/v1' });
    const gap = new Date(Date.now() + 1).toISOString();
    await new Promise(resolve => setTimeout(resolve, 5));
    service.configure({ baseUrl: 'http://localhost:9801/openmem/v1' });
    assert.equal(service.store.memory.allows(project.scopeId, gap), false);
    assert.equal(service.store.rows('SELECT * FROM capture_windows WHERE scopeId=?', project.scopeId).length, 2);
    assert.equal(service.store.memory.resolve('qwen-code', '/fixture/project')?.id, project.scopeId);
});
