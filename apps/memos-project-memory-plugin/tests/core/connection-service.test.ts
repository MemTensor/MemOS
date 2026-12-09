import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PluginService } from '../helpers/configured-service.ts';

function deferred<T>() {
    let resolve!: (value: T) => void;
    const promise = new Promise<T>(complete => { resolve = complete; });
    return { promise, resolve };
}

function setup(t: TestContext) {
    const home = mkdtempSync(join(tmpdir(), 'pm-connection-service-'));
    const service = new PluginService(home, { home, codexRoots: [] });
    t.after(async () => { await service.stop(); rmSync(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-account-a' });
    const project = service.store.bindProject('Project', '/fixture/project', 'space', service.config.value.baseUrl, 'qwen-code');
    const source = { agentType: 'qwen-code', nativeSessionId: 'session', cwd: project.root, turnKey: 'turn' };
    return { service, project, source, home };
}

test('credential changes invalidate capture, overview and host delivery markers', async t => {
    const { service, project, source } = setup(t);
    await service.createContext({ ...source, event: 'turn-start' });
    const turn = await service.event({ ...source, event: 'turn-start' });
    const binding = service.store.row('SELECT connectionId,boundAt FROM bindings WHERE objectId=?', project.scopeId)!;
    service.store.ensureProjectOverview(project.scopeId, 'space');
    service.store.saveProjectOverview(project.scopeId, String(binding.connectionId), 'space', String(binding.boundAt), 'Account A overview');
    service.store.markHostContextDelivered(source.agentType, source.nativeSessionId);
    service.store.markContextDelivered(turn.sessionId);
    assert.match(service.overview(service.store.session(turn.sessionId)!), /Account A overview/);
    service.configure({ apiKey: 'fixture-account-b' });
    assert.equal(await service.activation(source), false);
    assert.equal(service.overview(service.store.session(turn.sessionId)!), '');
    assert.equal(service.store.hostContextDelivered(source.agentType, source.nativeSessionId), false);
    assert.equal(Boolean(service.store.session(turn.sessionId)!.overviewDelivered), false);
    assert.equal(service.store.memory.get(project.scopeId)!.enabledAt, null);
});

test('search discards an old response after credentials change away and back in the same millisecond', async t => {
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
    const { service, source } = setup(t);
    const turn = await service.event({ ...source, event: 'turn-start' });
    const entered = deferred<void>();
    const response = deferred<{ content: string }>();
    service.cloud.call = async () => { entered.resolve(); return await response.promise as any; };
    const search = service.search({ sessionId: turn.sessionId, conversationId: turn.conversationId!, query: 'prior decision' });
    await entered.promise;
    service.configure({ apiKey: 'fixture-account-b' });
    service.configure({ apiKey: 'fixture-account-a' });
    response.resolve({ content: 'Old response' });
    const result = await search;
    assert.equal(result.status, 'UNAVAILABLE');
    assert.equal(result.data, null);
    assert.equal(service.store.row("SELECT id FROM recalls WHERE status='returned'"), undefined);
});

test('overview refresh discards an old response after credentials change away and back', async t => {
    const { service, project, source, home } = setup(t);
    const entered = deferred<void>();
    const response = deferred<{ topic_detail_list: unknown[] }>();
    service.cloud.call = async () => {
        entered.resolve();
        return await response.promise as any;
    };
    await service.event({ ...source, event: 'session-start' });
    await entered.promise;
    service.configure({ apiKey: 'fixture-account-b' });
    service.configure({ apiKey: 'fixture-account-a' });
    response.resolve({ topic_detail_list: [{ topic_summary: 'Old account overview' }] });
    await service.stop();
    // Read after the pending refresh drains, using a fresh service against the same database.
    const restarted = new PluginService(home, { home, codexRoots: [] });
    try {
        assert.equal(restarted.store.projectOverviewContent(project.scopeId), null);
    } finally { await restarted.stop(); }
});

test('an upload finishing after a credential switch keeps its original receipt and is not polled with the new key', async t => {
    const { service, source } = setup(t);
    await service.event({ ...source, event: 'turn-start', records: [{ sourceId: 'user', raw: { role: 'user', content: 'Original account task', timestamp: new Date().toISOString() } }] });
    await service.event({ ...source, event: 'turn-end' });
    const original = service.store.row('SELECT connectionId FROM batches')!.connectionId;
    const entered = deferred<void>();
    const response = deferred<{ success: boolean; task_id: string }>();
    const calls: string[] = [];
    service.cloud.call = async endpoint => {
        calls.push(endpoint);
        assert.equal(endpoint, 'add/message');
        entered.resolve();
        return await response.promise as any;
    };
    const sync = service.sync();
    await entered.promise;
    service.configure({ apiKey: 'fixture-account-b' });
    response.resolve({ success: true, task_id: 'account-a-task' });
    await sync;
    await service.sync();
    const delivery = service.store.row('SELECT connectionId,status,taskId FROM batch_deliveries')!;
    assert.equal(delivery.connectionId, original);
    assert.equal(delivery.status, 'accepted');
    assert.equal(delivery.taskId, 'account-a-task');
    assert.deepEqual(calls, ['add/message']);
});
