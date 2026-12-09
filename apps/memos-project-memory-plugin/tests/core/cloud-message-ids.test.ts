import { test } from 'node:test';
import assert from 'node:assert/strict';
import { cloudMessages } from '../../src/cloud/message-ids.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import { requestBodyBytes } from '../../src/cloud/protocol.ts';
import { filterUploadTraces, sourceMessageId } from '../../src/storage/upload-filter.ts';
import { Store } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import type { Message } from '../../src/adapters/types.ts';

const time = '2026-12-09T02:03:04.000Z';

test('long cloud IDs are deterministic short projections and keep original source metadata intact', () => {
    const rows = ['first', 'second'].map(sourceId => ({ sourceId, nativeSessionId: 'session',
        raw: { timestamp: time }, message: { role: 'user', content: 'same text', chat_time: time } }));
    const projected: Message[] = filterUploadTraces(rows).map(row => row.message!);
    const original = structuredClone(projected);
    assert.ok(projected.every(message => String(message.id).length > 36));
    const wire = cloudMessages(projected);
    assert.ok(wire.every(message => /^pm_[0-9a-f]{32}$/.test(String(message.id))));
    assert.notEqual(wire[0]!.id, wire[1]!.id);
    assert.deepEqual(cloudMessages(projected), wire);
    assert.deepEqual(cloudMessages(wire), wire);
    assert.deepEqual(projected, original);
    assert.deepEqual(wire.map(message => message.chat_time), [time, time]);
    assert.equal(sourceMessageId(rows[0]!), projected[0]!.id);
});

test('short existing IDs and missing IDs retain their established wire identity', () => {
    const messages = [{ role: 'user', content: 'one', id: 'short-id' },
        { role: 'assistant', content: 'two', id: '12345678-1234-1234-1234-123456789012' },
        { role: 'tool', content: 'three', tool_call_id: 'tool-call' }];
    assert.deepEqual(cloudMessages(messages), messages);
    assert.equal('id' in cloudMessages(messages)[2]!, false);
});

test('hashing includes the whole original ID and distinct split identities', () => {
    const prefix = 'native-'.repeat(9);
    const messages = ['first', 'second'].map(part => ({ role: 'assistant', content: 'same',
        id: prefix + ':part:' + part, tool_calls: [{ id: 'original-call' }] }));
    const wire = cloudMessages(messages);
    assert.notEqual(wire[0]!.id, wire[1]!.id);
    assert.deepEqual(wire.map(message => message.tool_calls), messages.map(message => message.tool_calls));
    const request = messageRequest('user', { id: 'session', agentType: 'host' }, 'space', messages);
    assert.deepEqual(request.messages, wire);
    assert.equal(requestBodyBytes(request), Buffer.byteLength(JSON.stringify(request)));
    assert.deepEqual(messages.map(message => message.id), ['first', 'second'].map(part => prefix + ':part:' + part));
});

test('accepted long-ID snapshots stay unchanged and still cover their historical sources', () => {
    const store = new Store(':memory:');
    try {
        const deliveries = new Deliveries(store), baseUrl = 'http://fixture';
        const project = store.bindProject('Project', '/project', 'space', baseUrl, 'qwen-code');
        const session = store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/project' });
        store.startTurn(session.id, 'turn');
        const sourceId = 'original-source';
        store.capture(session.id, [{ sourceId, raw: { timestamp: new Date(Date.now() + 1000).toISOString() },
            message: { role: 'user', content: 'confirmed fact' } }]);
        store.finalizeTurn(session.id, 'turn');
        const batch = store.batches()[0]!, trace = store.row('SELECT id FROM traces')!;
        assert.ok(String(batch.messages[0]!.id).length > 36);
        store.db.prepare("UPDATE batches SET status='completed',uploaded=1,attempts=1,taskId='accepted' WHERE id=?").run(batch.id);
        store.db.prepare('INSERT OR IGNORE INTO batch_traces VALUES(?,?)').run(batch.id, Number(trace.id));
        store.db.prepare("INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,attempts,taskId) VALUES(?,?,?,?,?,'completed',1,'accepted')")
            .run(batch.id, baseUrl, batch.connectionId, 'space', 'live');
        const before = store.rows('SELECT * FROM batches'), raw = store.rows('SELECT * FROM traces');
        const wire = deliveries.request(session.id, 'space', batch.messages);
        assert.ok(String(wire.messages[0]!.id).length <= 36);
        deliveries.queueHistory(project.scopeId, ['space'], [{ nativeSessionId: 'native', sourceId }]);
        assert.deepEqual(store.rows('SELECT * FROM batches'), before);
        assert.deepEqual(store.rows('SELECT * FROM traces'), raw);
        assert.equal(deliveries.historyPending(project.scopeId, [{ nativeSessionId: 'native', sourceId }]), 0);
    } finally { store.close(); }
});

test('a previously attempted upload with unknown acceptance cannot retry under a new wire ID', () => {
    const store = new Store(':memory:');
    try {
        const deliveries = new Deliveries(store), baseUrl = 'http://fixture';
        store.bindProject('Project', '/project', 'space', baseUrl, 'qwen-code');
        const session = store.registerSession({ agentType: 'qwen-code', nativeSessionId: 'native', cwd: '/project' });
        store.startTurn(session.id, 'turn');
        const capturedAt = new Date(Date.now() + 1000).toISOString();
        store.capture(session.id, [{ sourceId: 'original-source', raw: { timestamp: capturedAt }, message: { role: 'user', content: 'confirmed fact', chat_time: capturedAt } }]);
        store.finalizeTurn(session.id, 'turn');
        const batch = store.batches()[0]!;
        store.db.prepare("UPDATE batches SET attempts=1 WHERE id=?").run(batch.id);
        store.db.prepare("INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,attempts,acceptanceUnknown,enqueuedAt,nextRunAt) VALUES(?,?,?,?,?,'pending',1,1,?,0)")
            .run(batch.id, baseUrl, batch.connectionId, 'space', 'live', Date.now());
        const before = JSON.stringify(store.batches()[0]!.messages);
        const delivery = store.row('SELECT * FROM batch_deliveries')!;
        assert.equal(deliveries.ready(delivery), undefined);
        assert.equal(store.row('SELECT status FROM batch_deliveries')!.status, 'blocked');
        assert.equal(JSON.stringify(store.batches()[0]!.messages), before);
    } finally { store.close(); }
});
