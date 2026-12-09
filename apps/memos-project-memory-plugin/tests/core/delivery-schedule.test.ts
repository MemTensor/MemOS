import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store } from '../../src/storage/store.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { requestBodyBytes } from '../../src/cloud/protocol.ts';
import { Configuration } from '../../src/config/config.ts';

const week = 7 * 24 * 60 * 60 * 1000;
function setup(t: TestContext) {
    t.mock.timers.enable({ apis: ['Date'], now: Date.parse('2026-12-01T12:00:00Z') });
    const dir = mkdtempSync(join(tmpdir(), 'pm-delivery-schedule-'));
    const config = new Configuration(dir);
    config.update({ apiKey: 'fixture-key' });
    let store = new Store(join(dir, 'memory.sqlite'), config);
    let deliveries = new Deliveries(store);
    t.after(() => { store.close(); rmSync(dir, { recursive: true, force: true }); });
    store.setSpaceDomains(config.value.baseUrl, 'A', ['编程']);
    store.setSpaceDomains(config.value.baseUrl, 'B', ['编程']);
    const project = store.bindProject('Project', '/project', 'A', config.value.baseUrl, 'claude-code');
    store.db.prepare('UPDATE capture_windows SET startedAt=? WHERE scopeId=?').run('2019-01-01T00:00:00.000Z', project.scopeId);
    store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2019-01-01T00:00:00.000Z', project.scopeId);
    const session = store.registerSession({ agentType: 'claude-code', nativeSessionId: 'session', cwd: '/project' });
    const record = (id: string, timestamp = new Date().toISOString()) => {
        store.startTurn(session.id, id);
        store.capture(session.id, [{ sourceId: id, raw: { role: 'user', content: id, timestamp } }]);
        store.finalizeTurn(session.id, id);
        return { nativeSessionId: 'session', sourceId: id };
    };
    return { get store() { return store; }, get deliveries() { return deliveries; }, config, project, record,
        reopen() { store.close(); store = new Store(join(dir, 'memory.sqlite'), config); deliveries = new Deliveries(store); } };
}

test('retry eligibility uses persisted due time without attempt limit or duplicate enqueue reset', t => {
    const f = setup(t);
    f.record('retry'); f.deliveries.queueLive();
    const task = f.deliveries.pending()[0]!;
    assert.equal(task.enqueuedAt, Date.now());
    f.deliveries.update(task, { attempts: 5, nextRunAt: Date.now() + 15000 });
    assert.equal(f.deliveries.pending().length, 0);
    assert.equal(f.deliveries.ready(task), undefined);
    assert.equal(f.deliveries.nextRun(), Date.now() + 15000);
    t.mock.timers.tick(15000);
    f.deliveries.queueLive(); f.reopen();
    const retried = f.deliveries.pending()[0]!;
    assert.equal(retried.enqueuedAt, task.enqueuedAt);
    assert.equal(retried.attempts, 5);
    assert.ok(f.deliveries.ready(retried));
});

test('exact seven-day expiry removes executable work while preserving traces and live tombstones', t => {
    const f = setup(t);
    f.record('expire'); f.deliveries.queueLive();
    const task = f.deliveries.pending()[0]!;
    t.mock.timers.tick(week - 1); f.deliveries.expire();
    assert.equal(f.deliveries.pending().length, 1);
    t.mock.timers.tick(1);
    assert.equal(f.deliveries.ready(task), undefined);
    f.deliveries.expire(); f.deliveries.queueLive();
    assert.equal(f.deliveries.pending().length, 0);
    assert.equal(f.store.row('SELECT status FROM batch_deliveries')?.status, 'expired');
    assert.equal(f.store.row('SELECT status FROM batches')?.status, 'expired');
    assert.equal(f.store.rows('SELECT id FROM traces').length, 1);
    // A later reconstruction of the same source must not resurrect an expired delivery.
    f.store.db.prepare("UPDATE batches SET status='pending'").run();
    f.store.db.prepare(`INSERT INTO batches(id,sessionId,objectId,conversationId,messages,status,createdAt)
SELECT 'reconstructed',sessionId,objectId,NULL,messages,'pending',createdAt FROM batches WHERE id=?`).run(task.batchId);
    f.store.db.prepare("INSERT INTO batch_traces SELECT 'reconstructed',traceId FROM batch_traces WHERE batchId=?").run(task.batchId);
    f.deliveries.queueLive();
    assert.equal(f.store.rows('SELECT * FROM batch_deliveries').length, 1);
    assert.equal(f.deliveries.pending().length, 0);
});

test('historical source time does not age a newly requested upload; explicit retry can replace expired history', t => {
    const f = setup(t);
    const item = f.record('old-history', '2020-01-01T00:00:00.000Z');
    f.deliveries.queueHistory(f.project.scopeId, ['A'], [item]);
    const task = f.deliveries.pending()[0]!;
    assert.equal(task.enqueuedAt, Date.now());
    assert.equal(f.store.row('SELECT createdAt FROM batches WHERE id=?', task.batchId)?.createdAt, new Date().toISOString());
    assert.equal(f.store.row("SELECT json_extract(messages,'$[0].chat_time') AS time FROM batches WHERE id=?",task.batchId)?.time, '2020-01-01T00:00:00.000Z');
    t.mock.timers.tick(week); f.deliveries.expire();
    assert.equal(f.deliveries.historyRunning(f.project.scopeId), false);
    assert.match(f.deliveries.historyError(f.project.scopeId)!, /过期/);
    f.deliveries.queueHistory(f.project.scopeId, ['A'], [item]);
    assert.equal(f.deliveries.pending().length, 1);
    assert.equal(f.deliveries.pending()[0]!.enqueuedAt, Date.now());
});

test('expiry runs while paused and preserves the successful destination receipt', t => {
    const f = setup(t);
    const item = f.record('partial');
    f.store.bind(f.project.scopeId, 'B', f.config.value.baseUrl);
    f.deliveries.queueHistory(f.project.scopeId, ['A', 'B'], [item]);
    const [a, b] = f.deliveries.pending();
    f.deliveries.update(a!, { status: 'accepted', taskId: 'received', nextRunAt: Date.now() + 5000 });
    f.deliveries.update(b!, { status: 'blocked', error: 'uncertain' });
    f.config.update({ paused: true });
    assert.equal(f.deliveries.nextRun(), Date.now() + week);
    t.mock.timers.tick(week); f.deliveries.expire();
    assert.equal(f.store.row('SELECT status FROM batch_deliveries WHERE batchId=?', a!.batchId)?.status, 'accepted');
    assert.equal(f.store.row('SELECT status FROM batch_deliveries WHERE batchId=?', b!.batchId)?.status, 'expired');
    f.config.update({ paused: false });
    f.deliveries.queueHistory(f.project.scopeId, ['A', 'B'], [item]);
    assert.deepEqual(f.deliveries.pending().map(task => task.spaceId), ['B']);
});

test('status polls respect due times independently from upload eligibility', t => {
    const f = setup(t); f.record('poll'); f.deliveries.queueLive();
    const task = f.deliveries.pending()[0]!;
    f.deliveries.update(task, { status: 'accepted', taskId: 'task', nextRunAt: Date.now() + 5000 });
    assert.equal(f.deliveries.accepted().length, 0);
    assert.equal(f.deliveries.pending().length, 0);
    t.mock.timers.tick(5000);
    assert.equal(f.deliveries.accepted().length, 1);
});

test('legacy rows receive a one-time migration enqueue time, without reviving failed requests', t => {
    const f = setup(t); const item = f.record('legacy', '2020-01-01T00:00:00.000Z');
    f.deliveries.queueHistory(f.project.scopeId, ['A'], [item]);
    const task = f.deliveries.pending()[0]!;
    f.deliveries.update(task, { status: 'failed', attempts: 2 });
    for (const index of f.store.rows("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='batch_deliveries' AND sql IS NOT NULL"))
        f.store.db.exec(`DROP INDEX ${index.name}`);
    f.store.db.exec('ALTER TABLE batch_deliveries DROP COLUMN enqueuedAt; ALTER TABLE batch_deliveries DROP COLUMN nextRunAt');
    t.mock.timers.tick(1000); f.reopen();
    const migrated = f.store.row('SELECT * FROM batch_deliveries')!;
    assert.equal(migrated.enqueuedAt, Date.now());
    assert.equal(migrated.status, 'failed');
    t.mock.timers.tick(1000); f.reopen();
    assert.equal(f.store.row('SELECT enqueuedAt FROM batch_deliveries')!.enqueuedAt, migrated.enqueuedAt);
    assert.equal(f.deliveries.pending().length, 0);
});

test('stale destinations cannot occupy the bounded dispatch head or keep the scheduler immediately due', t => {
    const f = setup(t);
    for (let index = 0; index < 26; index++) f.record(`task-${index}`);
    f.deliveries.queueLive();
    assert.equal(f.deliveries.pending().length, 20);
    const rows = f.store.rows('SELECT rowid,* FROM batch_deliveries ORDER BY rowid');
    for (const task of rows.slice(0, 25))
        f.store.db.prepare('UPDATE batch_deliveries SET connectionId=? WHERE rowid=?').run('old-connection', Number(task.rowid));
    assert.equal(f.deliveries.pending().length, 1);
    assert.equal(f.deliveries.pending()[0]!.batchId, rows[25]!.batchId);
    f.deliveries.update(f.deliveries.pending()[0]!, { nextRunAt: Date.now() + 15000 });
    assert.equal(f.deliveries.nextRun(), Date.now() + 15000);
    assert.equal(f.deliveries.nextRun([]), Date.now() + week);
});


test('automatic history repacking retains the original expiry instead of extending retention', t => {
    const f = setup(t);
    const items = [f.record('first'), f.record('second')];
    f.deliveries.queueHistory(f.project.scopeId, ['A'], items);
    const task = f.deliveries.pending()[0]!;
    const messages = JSON.parse(String(task.messages));
    assert.equal(messages.length, 2);
    t.mock.timers.tick(week - 1000);
    f.config.update({ uploadMaxBytes: Math.max(...messages.map((message: any) => requestBodyBytes(f.config.value, f.deliveries.request(task.sessionId, 'A', [message])))) });
    assert.ok(f.deliveries.ready(task));
    assert.equal(f.deliveries.pending().length, 2);
    assert.ok(f.deliveries.pending().every(row => row.enqueuedAt === task.enqueuedAt));
    t.mock.timers.tick(1000); f.deliveries.expire();
    assert.equal(f.deliveries.pending().length, 0);
});

test('restart blocks interrupted sends without replaying them or resetting their retention deadline', t => {
    const f = setup(t); f.record('interrupted'); f.deliveries.queueLive();
    const task = f.deliveries.pending()[0]!;
    f.deliveries.update(task, { status: 'sending', attempts: 1 });
    assert.equal(f.deliveries.isPending(task), true);
    t.mock.timers.tick(5000); f.reopen();
    const recovered = f.store.row('SELECT * FROM batch_deliveries')!;
    assert.equal(recovered.status, 'blocked');
    assert.match(String(recovered.error), /上传结果不确定/);
    assert.equal(recovered.attempts, 1);
    assert.equal(recovered.enqueuedAt, task.enqueuedAt);
    assert.equal(f.store.row('SELECT status FROM batches')!.status, 'blocked');
    assert.equal(f.deliveries.isPending(task), false);
    f.deliveries.queueLive();
    assert.equal(f.deliveries.pending().length, 0);
    assert.equal(f.store.rows('SELECT * FROM batch_deliveries').length, 1);
    t.mock.timers.tick(week - 5000); f.deliveries.expire();
    assert.equal(f.store.row('SELECT status FROM batch_deliveries')!.status, 'expired');
});

test('an in-flight task that expires cannot be restored to pending by failure handling', t => {
    const f = setup(t); f.record('expires-in-flight'); f.deliveries.queueLive();
    const task = f.deliveries.pending()[0]!;
    f.deliveries.update(task, { status: 'sending', attempts: 1 });
    t.mock.timers.tick(week); f.deliveries.expire();
    assert.equal(f.deliveries.isPending(task), false);
    assert.equal(f.store.row('SELECT status FROM batch_deliveries')!.status, 'expired');
});

test('malformed accepted receipts cannot spin polling or leave history running after restart', t => {
    const f = setup(t); const item = f.record('malformed-receipt');
    f.deliveries.queueHistory(f.project.scopeId, ['A'], [item]);
    const task = f.deliveries.pending()[0]!;
    for (const taskId of [null, '', '   ']) {
        f.deliveries.update(task, { status: 'accepted', taskId, attempts: 1 });
        assert.equal(f.deliveries.nextRun(), undefined);
        assert.equal(f.deliveries.accepted().length, 0);
        f.reopen();
        const recovered = f.store.row('SELECT * FROM batch_deliveries')!;
        assert.equal(recovered.status, 'processing-failed');
        assert.match(String(recovered.error), /task_id/);
        assert.equal(recovered.enqueuedAt, task.enqueuedAt);
        assert.equal(f.store.row('SELECT uploaded FROM batches WHERE id=?', task.batchId)!.uploaded, 1);
        assert.equal(f.deliveries.historyRunning(f.project.scopeId), false);
        assert.match(f.deliveries.historyError(f.project.scopeId)!, /task_id/);
        assert.equal(f.deliveries.nextRun(), undefined);
        assert.equal(f.deliveries.pending().length, 0);
        f.deliveries.queueHistory(f.project.scopeId, ['A'], [item]);
        assert.equal(f.store.rows('SELECT * FROM batch_deliveries').length, 1);
    }
});
