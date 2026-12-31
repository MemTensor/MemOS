import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Message } from '../../src/adapters/types.ts';
import { uploadBudget } from '../../src/cloud/upload.ts';
import { Configuration } from '../../src/config/config.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { Store } from '../helpers/configured-service.ts';

const question = { id: 'q', role: 'user', content: 'question' };
const answer = { id: 'a', role: 'assistant', content: 'answer' };
const late = { id: 'late', role: 'assistant', content: 'late' };

function fixture(t: TestContext, secondSpace?: string) {
    const dir = mkdtempSync(join(tmpdir(), 'pm-snapshot-'));
    const config = new Configuration(dir, { env: {}, home: dir });
    config.update({ apiKey: 'fixture', baseUrl: 'http://fixture', uploadMaxTokens: 420 });
    const store = new Store(':memory:', config, dir);
    t.after(() => { store.close(); rmSync(dir, { recursive: true, force: true }); });
    const deliveries = new Deliveries(store);
    const { scopeId } = store.bindProject('P', '/project', 'A', config.value.baseUrl, 'pi');
    if (secondSpace) store.bind(scopeId, secondSpace, config.value.baseUrl);
    const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: '/project' });
    const time = new Date(Date.now() + 2000).toISOString();
    let sequence = 0;
    const capture = (items: (Message & { id: string })[], nativeTurnId = 'turn') => store.capture(session.id, items.map(item => {
        const message = { ...item, chat_time: time };
        return { sourceId: 'source-' + sequence++, nativeTurnId, raw: { message }, message };
    }));
    store.startTurn(session.id, 'turn');
    const finish = () => store.finalizeTurn(session.id, 'turn', time);
    const drain = () => {
        const sent: [string, string][] = [];
        for (let job = deliveries.nextPending(); job; job = deliveries.nextPending()) {
            const claim = deliveries.ready(job);
            if (!claim) continue; // A changed budget can repack an unsent request.
            for (const m of JSON.parse(claim.messages)) sent.push([claim.spaceId, m.id]);
            deliveries.update(claim, { status: 'accepted', attempts: 1, taskId: claim.batchId });
        }
        return sent;
    };
    return { store, deliveries, config, session, capture, finish, drain };
}

for (const invalidTime of [false, true]) test(invalidTime ? 'an uncertain pause keeps the snapshot' : 'a confirmed pause releases only the snapshot', t => {
    const { store, config, deliveries, capture, finish } = fixture(t);
    capture([question, answer]);
    finish();
    const [before] = store.batches();
    config.value.uploadPauses = [{ start: 0 }];
    if (invalidTime) store.db.exec("UPDATE traces SET message=json_set(message,'$.chat_time','invalid')");
    const traces = store.rows('SELECT * FROM traces');
    deliveries.queueLive();
    assert.deepEqual(store.batch(before.id), invalidTime ? { ...before, status: 'local_only' }
        : { ...before, status: 'local_only', messages: [], messageTraceIds: null });
    assert.deepEqual(store.rows('SELECT * FROM traces'), traces);
    assert.deepEqual(store.rows('SELECT * FROM batch_deliveries'), []);
});

test('a skipped oversized call keeps the parent snapshot when other messages are queued', t => {
    const { store, deliveries, capture, finish, drain } = fixture(t);
    capture([question, { id: 'c', role: 'assistant', content: '', tool_calls: [
        { id: 'big', type: 'function', function: { name: 'run', arguments: 'long '.repeat(1300) } },
    ] }, { id: 'r', role: 'tool', tool_call_id: 'big', content: 'result' }, answer]);
    finish();
    const [before] = store.batches();
    deliveries.queueLive();
    assert.deepEqual(store.batch(before.id), { ...before, status: 'local_only' });
    assert.deepEqual(drain(), [['A', 'q'], ['A', 'a']]);
});

test('splitting for only one of the original destinations keeps the parent snapshot', t => {
    const { store, deliveries, capture, finish } = fixture(t, 'B');
    capture([question, { ...answer, content: 'abc '.repeat(1000) }]);
    finish();
    const [before] = store.batches();
    store.db.exec("UPDATE bindings SET captureStartsAt='2999-01-01T00:00:00.000Z' WHERE spaceId='B'");
    deliveries.queueLive();
    assert.ok(deliveries.pending().length > 1);
    assert.ok(deliveries.pending().every(job => job.spaceId === 'A'));
    assert.deepEqual(store.batch(before.id), { ...before, status: 'local_only' });
});

test('a new turn does not reproject a previous split turn after its children were accepted', t => {
    const { store, session, deliveries, capture, finish, drain } = fixture(t);
    capture([question, { ...answer, content: 'abc '.repeat(1000) }]);
    finish();
    const [parent] = store.batches();
    deliveries.queueLive();
    assert.ok(deliveries.pending().length > 1);
    assert.deepEqual(store.batch(parent.id), { ...parent, status: 'local_only', messages: [], messageTraceIds: null });
    assert.equal(store.row('SELECT count(*) n FROM batch_traces WHERE batchId=?', parent.id)?.n, 2);
    drain();
    const project = t.mock.method(store, 'uploadTraces');
    store.startTurn(session.id, 'next');
    capture([{ ...question, id: 'next-question' }], 'next');
    deliveries.queueLive();
    assert.equal(project.mock.callCount(), 0);
    assert.deepEqual(deliveries.pending(), []);
});

test('a refreshed split turn matches older separate prose, call and wrapped result receipts', t => {
    const { store, deliveries, capture, finish, drain } = fixture(t);
    const block = { type: 'text', text: 'tool output' };
    capture([question, { id: 'c', role: 'assistant', content: [
        { type: 'text', text: 'before' }, { type: 'tool-call', id: 'call', name: 'run', arguments: '{}' },
    ] }, { id: 'r', role: 'tool', tool_call_id: 'call', content: [block] }, { ...answer, content: 'abc '.repeat(1000) }]);
    finish();
    deliveries.queueLive();
    assert.ok(deliveries.pending().length > 1);
    for (const job of deliveries.pending()) {
        const previous = store.batch(job.batchId)!.messages.flatMap(m => {
            if (m.id === 'r') return [{ ...m, content: JSON.stringify([block]) }];
            if (m.id !== 'c') return [m];
            const { tool_calls, ...prose } = m;
            return [{ ...prose, id: 'c:part:0' }, { ...m, id: 'c:part:1', content: '' }];
        });
        store.db.prepare('UPDATE batches SET messages=? WHERE id=?').run(JSON.stringify(previous), job.batchId);
        deliveries.update(job, { status: 'accepted', attempts: 1, taskId: job.batchId });
    }
    store.db.exec('UPDATE batches SET messageTraceIds=NULL');
    capture([late]);
    deliveries.queueLive();
    assert.deepEqual(drain(), [['A', 'late']]);
    deliveries.queueLive();
    assert.deepEqual(deliveries.pending(), []);
});

test('late output reaches both whole and split destinations while one part is sending', t => {
    const b = 'b7aa3b2b-53fe-4dc1-b0ea-3eae41c2dce6';
    const { store, deliveries, config, session, capture, finish, drain } = fixture(t, b);
    capture([question, { ...answer, content: 'answer '.repeat(550) }]);
    finish();
    const [batch] = store.batches();
    const budget = uploadBudget(17500, config.value.uploadUserId, session, b);
    config.update({ uploadMaxTokens: budget.tokens(batch.messages) - 1 });
    deliveries.queueLive();
    assert.ok(deliveries.pending().some(job => job.spaceId === 'A' && job.batchId === batch.id));
    const parts = deliveries.pending().filter(job => job.spaceId === b);
    assert.equal(parts.length, 2);
    const first = deliveries.ready(parts[0])!;
    deliveries.update(first, { status: 'sending', attempts: 1 });
    let queued = false;
    store.onUploadQueued = () => { queued = true; };
    capture([late]);
    deliveries.update(first, { status: 'accepted', taskId: 'first' });
    if (queued) deliveries.queueLive();
    const sent = drain();
    deliveries.queueLive();
    sent.push(...drain());
    assert.deepEqual(sent.filter(([, id]) => id === 'late').map(([space]) => space).sort(), ['A', b]);
});

for (const delayed of ['call', 'result']) test('manual retry rechecks a late search ' + delayed, t => {
    const { deliveries, capture, finish, drain } = fixture(t);
    const result = { id: 'r', role: 'tool', tool_call_id: 's',
        content: JSON.stringify({ ok: true, status: 'FOUND', data: { content: 'retrieved' } }) };
    // Separate host records can share a message ID. Only the business answer should survive.
    const call = { id: answer.id, role: 'assistant', content: '', tool_calls: [
        { id: 's', type: 'function', function: { name: 'Bash', arguments: JSON.stringify({ command: 'memos search q' }) } },
    ] };
    const [initial, missing] = delayed === 'call' ? [result, call] : [call, result];
    capture([question, initial, answer]);
    finish();
    deliveries.queueLive();
    const job = deliveries.ready(deliveries.nextPending()!)!;
    assert.deepEqual(JSON.parse(job.messages).map((m: Message) => m.id), ['q', initial.id, 'a']);
    deliveries.update(job, { status: 'sending', attempts: 1 });
    deliveries.update(job, { status: 'blocked' });
    capture([missing]);
    const [review] = deliveries.reviews().items;
    deliveries.resolveReview({ ...review, decision: 'retry' });
    assert.deepEqual(deliveries.pending().flatMap(job => JSON.parse(job.messages).map((m: Message) => m.content)), ['question', 'answer']);
    assert.deepEqual(drain(), [['A', 'q'], ['A', 'a']]);
});
