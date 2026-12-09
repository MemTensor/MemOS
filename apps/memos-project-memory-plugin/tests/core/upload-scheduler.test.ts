import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService } from '../../src/server/service.ts';

async function setup(t: TestContext) {
    const dir = mkdtempSync(join(tmpdir(), 'pm-scheduler-'));
    const service = new PluginService(dir, { home: dir, codexRoots: [] });
    t.after(async () => { await service.stop(); rmSync(dir, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture-key' });
    service.store.setSpaceDomains(service.config.value.baseUrl, 'A', ['编程']);
    service.store.bindProject('Project', '/project', 'A', service.config.value.baseUrl, 'qwen-code');
    service.cloud.call = async () => ({ success: true, task_id: 'task', status: 'completed', memory_views: { project: { open_episode_messages: 0 } } }) as any;
    const record = async (id: string) => {
        const event = { agentType: 'qwen-code', nativeSessionId: id, cwd: '/project', turnKey: id };
        await service.event({ ...event, event: 'turn-start', records: [{ sourceId: id, raw: { role: 'user', content: id, timestamp: new Date().toISOString() } }] });
        await service.event({ ...event, event: 'turn-end' });
    };
    return { service, record, dir };
}

test('retries grow beyond two attempts without blocking another task or ignoring Retry-After', async t => {
    const { service, record } = await setup(t);
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
    await record('A'); await record('B');
    const calls: string[] = [];
    service.cloud.call = async (endpoint, body: any) => {
        if (endpoint === 'get/status') return { status: 'completed', memory_views: { project: { open_episode_messages: 0 } } } as any;
        const id = body.messages[0].content; calls.push(id);
        if (id === 'A') throw Object.assign(new Error('busy'), { httpStatus: 429, retryAfterMs: 12000 });
        return { success: true, task_id: 'task-B' } as any;
    };
    await service.sync();
    assert.deepEqual(calls, ['A', 'B']);
    let previous = 0;
    for (let attempt = 1; attempt <= 4; attempt++) {
        const row = service.store.row("SELECT * FROM batch_deliveries WHERE status='pending'")!;
        assert.equal(row.attempts, attempt);
        const delay = Number(row.nextRunAt) - Date.now();
        assert.ok(delay >= 12000); assert.ok(delay >= previous); previous = delay;
        await service.sync(); assert.equal(calls.length, attempt + 1);
        t.mock.timers.tick(delay); await service.sync();
    }
    assert.equal(service.store.row("SELECT attempts FROM batch_deliveries WHERE status='pending'")?.attempts, 5);
});

test('expired tasks are cleaned while paused and do not upload on resume', async t => {
    const { service, record } = await setup(t);
    t.mock.timers.enable({ apis: ['Date'], now: Date.now() });
    await record('expired'); service.deliveries.queueLive();
    service.configure({ paused: true });
    t.mock.timers.tick(7 * 24 * 60 * 60 * 1000);
    await service.sync();
    assert.equal(service.store.row('SELECT status FROM batch_deliveries')?.status, 'expired');
    let uploads = 0; service.cloud.call = async () => { uploads++; throw new Error('unexpected'); };
    service.configure({ paused: false }); await service.sync(); assert.equal(uploads, 0);
});

async function settle() {
    for (let i = 0; i < 15; i++) await new Promise<void>(resolve => setImmediate(resolve));
}

test('background wake uploads a new task while an earlier status poll waits, without overlapping uploads', async t => {
    const { service, record } = await setup(t);
    t.mock.timers.enable({ apis: ['Date', 'setTimeout', 'setInterval'], now: Date.now() });
    const sent: string[] = [];
    let finishPoll: ((value: any) => void) | undefined;
    let finishUpload: ((value: any) => void) | undefined;
    service.cloud.call = async (endpoint, body: any) => {
        if (endpoint === 'get/status') return new Promise(resolve => { finishPoll = resolve; });
        sent.push(body.messages[0].content);
        if (sent.length === 2) return new Promise(resolve => { finishUpload = resolve; });
        return { success: true, task_id: 'task-A' } as any;
    };
    service.start(); await record('A');
    t.mock.timers.tick(0); await settle(); t.mock.timers.tick(0); await settle();
    assert.deepEqual(sent, ['A']); assert.ok(finishPoll);
    await record('B'); t.mock.timers.tick(0); await settle();
    assert.deepEqual(sent, ['A', 'B']); assert.ok(finishUpload);
    await record('C'); t.mock.timers.tick(0); await settle();
    assert.deepEqual(sent, ['A', 'B']);
    finishUpload!({ success: true, task_id: 'task-B' }); await settle();
    t.mock.timers.tick(0); await settle();
    assert.deepEqual(sent, ['A', 'B', 'C']);
    const stopping = service.stop();
    finishPoll!({ status: 'completed', memory_views: { project: { open_episode_messages: 0 } } });
    await stopping;
});

test('shutdown waits for in-flight work before closing SQLite and does not dispatch another task', async t => {
    const { service, record } = await setup(t);
    await record('A'); await record('B');
    let finish: ((value: any) => void) | undefined;
    let calls = 0;
    service.cloud.call = async () => { calls++; return new Promise(resolve => { finish = resolve; }); };
    const work = service.sync(); await settle(); assert.ok(finish);
    const stopped = service.stop();
    assert.ok(service.store.row('SELECT 1 AS alive'));
    finish!({ success: true, task_id: 'task' }); await work; await stopped;
    assert.equal(calls, 1);
    assert.throws(() => service.store.row('SELECT 1'));
});

test('shutdown persists an uncertain upload and restart never resends it', async t => {
    const { service, record, dir } = await setup(t);
    await record('uncertain');
    let rejectUpload: ((reason: unknown) => void) | undefined;
    service.cloud.call = async () => new Promise((_resolve, reject) => { rejectUpload = reject; });
    const work = service.sync(); await settle(); assert.ok(rejectUpload);
    assert.equal(service.store.row('SELECT status FROM batch_deliveries')?.status, 'sending');
    const stopped = service.stop();
    rejectUpload!(Object.assign(new Error('aborted after send'), { uncertain: true }));
    await work; await stopped;
    const restarted = new PluginService(dir, { home: dir, codexRoots: [] });
    t.after(() => restarted.close());
    assert.equal(restarted.store.row('SELECT status FROM batch_deliveries')?.status, 'blocked');
    let sends = 0; restarted.cloud.call = async () => { sends++; throw new Error('unexpected'); };
    await restarted.sync(); assert.equal(sends, 0);
    await restarted.stop();
});

test('shutdown keeps SQLite open until active HTTP handlers drain', async t => {
    const { service } = await setup(t);
    let finishRequest: (() => void) | undefined;
    const drained = new Promise<void>(resolve => { finishRequest = resolve; });
    let stopped = false;
    const stopping = service.stop(drained).then(() => { stopped = true; });
    await settle(); assert.equal(stopped, false);
    assert.ok(service.store.row('SELECT 1 AS alive'));
    finishRequest!(); await stopping;
    assert.throws(() => service.store.row('SELECT 1'));
});

test('a malformed acceptance response is blocked rather than replayed or polled forever', async t => {
    const { service, record } = await setup(t);
    await record('invalid-receipt');
    let calls = 0;
    service.cloud.call = async () => { calls++; return { success: true, task_id: '   ' } as any; };
    await service.sync(); await service.sync();
    assert.equal(calls, 1);
    assert.equal(service.store.row('SELECT status FROM batch_deliveries')?.status, 'blocked');
    assert.ok(service.deliveries.nextRun()! > Date.now());
});
