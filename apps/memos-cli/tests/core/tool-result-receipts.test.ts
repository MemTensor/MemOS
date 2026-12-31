import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { Store } from '../helpers/configured-service.ts';
import type { Message } from '../../src/adapters/types.ts';
import { rememberHistoryDownload } from '../../src/storage/history-downloads.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { matchingReceipt, restoreUploadFragments } from '../../src/cloud/upload-capacity.ts';

function fixture(t: TestContext, partial: boolean, variant?: 'legacy' | 'untimed' | 'command') {
    const store = new Store(':memory:');
    const agentType = variant === 'command' ? 'claude-code' : 'workbuddy';
    t.after(() => store.close());
    const deliveries = new Deliveries(store);
    const url = 'http://fixture', nativeSessionId = 'session', sourceId = 'result';
    store.setSpaceDomains(url, 'A', ['编程']);
    const { scopeId } = store.bindProject('project', '/project', 'A', url, agentType);
    const session = store.registerSession({ agentType, nativeSessionId, cwd: '/project' });
    const turn = store.startTurn(session.id, 'turn', false);
    const text = JSON.stringify({ path: 'C:\\docs\\data', value: '中文 "quoted"'.repeat(50) });
    const output = { type: 'text', text: JSON.stringify([{ type: 'text', text }]) };
    const raw = variant === 'command' ? {} : { type: 'function_call_result', toolOutputKind: 'object' };
    const message = { role: 'tool', tool_call_id: 'c', chat_time: '2026-01-01T00:00:00.000Z',
        ...(variant === 'command' ? { content: text, exit_code: 7 }
            : { name: 'mcp__memos_project_memory__get_memory', content: JSON.stringify(output) }) };
    const conversationId = String(turn.id);
    store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
        .run(session.id, conversationId, sourceId, JSON.stringify(raw), JSON.stringify(message), '2000-01-01T00:00:00.000Z');
    store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(message.chat_time, conversationId);
    const record = { nativeSessionId, sourceId, replay: { sourceId, conversationId, raw, message } };
    const queue = (space: string) => [...deliveries.sessionHistoryBatches(scopeId, space, nativeSessionId, [record])]
        .filter(id => typeof id === 'string').flatMap(id => store.batch(id)!.messages);

    // Freeze the actual pre-upgrade wire layout, including its original offsets and digest.
    const initial = queue('A');
    assert.equal(initial.length, 1);
    if (variant === 'command') assert.equal(JSON.parse(String(initial[0]!.content)).exit_code, 7);
    const previous: Message = { ...initial[0]!, content: message.content };
    if (variant === 'untimed') delete previous.chat_time;
    const received: Message = partial ? matchingReceipt(previous, 0, 147)! : previous;
    const target = deliveries.nextPending()!;
    if (variant === 'legacy') {
        delete received.id;
        delete received.chat_time;
    }
    const frozen = JSON.stringify([received]);
    store.db.prepare('UPDATE batches SET messages=? WHERE id=?').run(frozen, target.batchId);
    deliveries.update(target, { status: 'accepted', attempts: 1, taskId: 'legacy' });
    return { store, deliveries, scopeId, url, text, message, queue, previous, received, frozen, target };
}

for (const expired of [false, true]) for (const partial of [false, true]) {
    test(`WorkBuddy ${partial ? 'partial' : 'full'} wrapped result survives upgrade with ${expired ? 'digest only' : 'frozen body'}`, t => {
        const { store, deliveries, scopeId, url, text, message, queue, previous, received, frozen, target } = fixture(t, partial);
        if (expired) {
            assert.equal(store.expireLiveTraces(deliveries), 1);
            assert.equal(store.row('SELECT COUNT(*) n FROM history_receipts')!.n, 1);
            assert.deepEqual(store.batch(String(target.batchId))!.messages, []);
        }
        if (partial) Object.defineProperty(store, 'uploadMaxTokens', { value: 400 });
        const remaining = queue('A');
        if (partial) {
            assert.ok(remaining.length > 1, 'the new budget splits the old continuation');
            assert.equal(remaining.map(m => m.content).join(''), previous.content.slice(String(received.content).length));
            assert.deepEqual(restoreUploadFragments([received, ...remaining]), [previous]);
        } else assert.deepEqual(remaining, []);
        assert.deepEqual(queue('A'), [], 'a queued continuation also blocks duplicate delivery');
        if (!expired) {
            assert.equal(store.row('SELECT messages FROM batches WHERE id=?', target.batchId)!.messages, frozen);
            assert.deepEqual(JSON.parse(String(store.row('SELECT message FROM traces')!.message)), message);
        }
        store.bind(scopeId, 'B', url);
        assert.deepEqual(queue('B'),[]);

    });
}

test('an earlier tool result with the same ID cannot suppress a corrected body', t => {
    const { store, message, queue, previous } = fixture(t, false);
    const corrected = JSON.stringify({ value: 'corrected' });
    const content = JSON.stringify({ type: 'text', text: JSON.stringify([{ type: 'text', text: corrected }]) });
    store.db.prepare('UPDATE traces SET message=?').run(JSON.stringify({ ...message, content }));
    assert.deepEqual(queue('A'), [{ ...previous, content: corrected }]);
    assert.deepEqual(queue('A'), []);
});

test('pre-metadata snapshots still cover a wrapped result before and after retention', t => {
    const { store, deliveries, queue } = fixture(t, false, 'legacy');
    assert.deepEqual(queue('A'), []);
    assert.equal(store.expireLiveTraces(deliveries), 1);
    assert.deepEqual(queue('A'), []);
});

test('an uncertain pre-upgrade request cannot be silently retried in the new layout', t => {
    const { store, queue, frozen, target } = fixture(t, false);
    store.db.prepare("UPDATE batch_deliveries SET status='blocked', acceptanceUnknown=1 WHERE batchId=?").run(target.batchId);
    assert.deepEqual(queue('A'), []);
    assert.equal(store.row('SELECT messages FROM batches WHERE id=?', target.batchId)!.messages, frozen);
});

test('both receipt layouts suppress downloaded history before comparing the body', t => {
    const { store, queue, message, previous, target, scopeId, url } = fixture(t, false);
    const download = { data: { messages: [{ role: 'user', content: 'HISTORY_ONLY' }] } };
    rememberHistoryDownload(store.db, { agentType: 'workbuddy', nativeSessionId: 'session' }, download);
    const wrap = (value: unknown) => JSON.stringify({ type: 'text', text: JSON.stringify(value) });
    const marker = { type: 'memos_history_read', message_count: 1 };
    store.db.prepare('UPDATE traces SET message=?').run(JSON.stringify({ ...message, content: wrap(download) }));
    store.db.prepare('UPDATE batches SET messages=? WHERE id=?')
        .run(JSON.stringify([{ ...previous, content: wrap(marker) }]), target.batchId);
    assert.deepEqual(queue('A'), []);
    store.bind(scopeId, 'B', url);
    assert.deepEqual(queue('B'),[]);
});

for (const expired of [false, true]) for (const partial of [false, true]) {
    test(`a recovered host timestamp preserves ${partial ? 'partial' : 'complete'} coverage with ${expired ? 'digest' : 'snapshot'}`, t => {
        const { store, deliveries, queue, previous, received, message } = fixture(t, partial, 'untimed');
        if (expired) {
            const original: Message = { ...message };
            delete original.chat_time;
            store.db.prepare('UPDATE traces SET message=?').run(JSON.stringify(original));
            assert.equal(store.expireLiveTraces(deliveries), 1);
        }
        const remaining = queue('A');
        if (partial) {
            assert.equal(remaining.map(m => m.content).join(''), String(previous.content).slice(147));
            assert.deepEqual(restoreUploadFragments([received, ...remaining]), [previous]);
        } else assert.deepEqual(remaining, []);
        assert.deepEqual(queue('A'), []);
    });
}

for (const expired of [false, true]) for (const partial of [false, true]) {
    test(`pre-upgrade exit code coverage survives ${expired ? 'retention' : 'a frozen batch'} (${partial ? 'partial' : 'full'})`, t => {
        const { store, deliveries, queue, previous, received } = fixture(t, partial, 'command');
        if (expired) assert.equal(store.expireLiveTraces(deliveries), 1);
        const remaining = queue('A');
        if (partial) assert.deepEqual(restoreUploadFragments([received, ...remaining]), [previous]);
        else assert.deepEqual(remaining, []);
        assert.deepEqual(queue('A'), []);
    });
}
