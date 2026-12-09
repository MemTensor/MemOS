import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync, writeFileSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { PluginService } from '../helpers/configured-service.ts';
import type { Message } from '../../src/adapters/types.ts';
import { countUploadText, uploadTokens, splitUploadRows, splitRejectedUpload, pendingUploadRows, restoreUploadFragments, uploadFragmentKey } from '../../src/cloud/upload-capacity.ts';
import { messageRequest } from '../../src/cloud/upload.ts';
import { Configuration, defaultUploadMaxTokens } from '../../src/config/config.ts';
import { addMemory } from '../../src/server/add.ts';

test('the agreed budget counts Han characters and whitespace-separated non-Han words, including mixed Unicode', () => {
    assert.equal(countUploadText(''), 0);
    assert.equal(countUploadText('   \n\t'), 0);
    assert.equal(countUploadText('中文𠀀'), 3);
    assert.equal(countUploadText('hello\tworld\nagain'), 3);
    assert.equal(countUploadText('中文 hello world 混合ABC 𠀀 🧑‍💻'), 9);
    assert.equal(uploadTokens([{ role: 'assistant', content: '正文', reasoning_content: '推理',
        tool_calls: [{ id: 'identity-does-not-count', function: { name: 'bash', arguments: '{"cmd":"read file"}' } }] }]), 7);
});

test('packing is exact at the token boundary and keeps fitting call/result pairs together', () => {
    const rows = [{ message: { role: 'user', content: '甲'.repeat(39000) } }, { message: { role: 'assistant', content: '乙' } }];
    assert.deepEqual(splitUploadRows(rows, 39000).map(part => uploadTokens(part.map(row => row.message))), [39000, 1]);
    const messages: Message[] = [{ role: 'user', content: '问题' },
        { role: 'assistant', content: '', tool_calls: [{ id: 'call', function: { name: 'run', arguments: '{}' } }] },
        { role: 'tool', content: '结果', tool_call_id: 'call' }];
    const parts = splitUploadRows(messages.map(message => ({ message })), 4);
    assert.deepEqual(parts.map(part => part.map(row => row.message.role)), [['user'], ['assistant', 'tool']]);
});

test('lossless fragments keep Unicode, whitespace, IDs and times, resume at uncovered offsets and stay local', () => {
    const original: Message = { id: 'source', role: 'tool', tool_call_id: 'call', chat_time: '2026-12-09T04:42:21.000Z',
        content: '  中文\nhello world\t𠀀🧑‍💻\n继续 完整正文  ' };
    const before = structuredClone(original);
    const pieces = splitUploadRows([{ message: original }], 4).flat();
    assert.ok(pieces.length > 1);
    assert.equal(pieces.map(row => row.message.content).join(''), original.content);
    assert.deepEqual(restoreUploadFragments(pieces.map(row => row.message)), [original]);
    const received = pieces.slice(0, 2).map(row => row.message);
    const remaining = pendingUploadRows([{ message: original }], received);
    const resumed = splitUploadRows(remaining, 3).flat().map(row => row.message);
    assert.deepEqual(restoreUploadFragments([...received, ...resumed]), [original]);
    for (const piece of pieces) {
        assert.ok(uploadTokens([piece.message]) <= 4);
        assert.equal(piece.message.chat_time, original.chat_time);
        assert.equal(piece.message.tool_call_id, original.tool_call_id);
    }
    const wire = messageRequest('user', { id: 'session', agentType: 'host' }, 'space', pieces.map(row => row.message));
    assert.ok(wire.messages.every(message => !Object.hasOwn(message, uploadFragmentKey)));
    assert.equal(new Set(wire.messages.map(message => message.id)).size, pieces.length);
    assert.deepEqual(original, before);
});

test('a partial fragment receipt cannot cover a whole source, and an oversized atomic call is retained explicitly', () => {
    const message: Message = { id: 'source', role: 'assistant', content: '正文正文正文' };
    const pieces = splitUploadRows([{ message }], 2).flat().map(row => row.message);
    assert.ok(restoreUploadFragments(pieces.slice(0, 1)).every(value => Object.hasOwn(value, uploadFragmentKey)));
    const call: Message = { id: 'call-message', role: 'assistant', content: '',
        tool_calls: [{ id: 'call', function: { name: 'run', arguments: '{"text":"超长中文工具参数"}' } }] };
    const before = structuredClone(call);
    assert.throws(() => splitUploadRows([{ message: call }], 2), /工具调用参数超过/);
    assert.deepEqual(call, before);
});

test('legacy byte settings are removed rather than reinterpreted as tokens', () => {
    const home = mkdtempSync(join(tmpdir(), 'pm-token-config-'));
    try {
        writeFileSync(join(home, 'config.json'), JSON.stringify({ baseUrl: 'http://fixture', uploadMaxBytes: 800 }));
        const config = new Configuration(home, { home });
        assert.equal(config.value.uploadMaxTokens, 19000);
        assert.equal(Object.hasOwn(JSON.parse(readFileSync(config.path, 'utf8')), 'uploadMaxBytes'), false);
        config.update({ uploadMaxTokens: 39000 });
        assert.equal(new Configuration(home, { home }).value.uploadMaxTokens, 39000);
        config.update({ uploadMaxTokens: 100 });
        assert.equal(new Configuration(home, { home }).value.uploadMaxTokens, 100);
        assert.throws(() => config.update({ uploadMaxTokens: 0 }), /正整数/);
        assert.throws(() => config.update({ uploadMaxBytes: 39000 } as any), /uploadMaxTokens/);
    } finally { rmSync(home, { recursive: true, force: true }); }
});

function fixture(t: TestContext, limit = defaultUploadMaxTokens) {
    const home = mkdtempSync(join(tmpdir(), 'pm-upload-tokens-'));
    let service = new PluginService(home, { home, codexRoots: [] });
    t.after(() => { service.close(); rmSync(home, { recursive: true, force: true }); });
    service.configure({ apiKey: 'fixture', uploadMaxTokens: limit });
    const project = service.store.bindProject('Project', '/project', 'space', service.config.value.baseUrl, 'deepseek-harness');
    const session = service.store.registerSession({ agentType: 'deepseek-harness', nativeSessionId: 'native', cwd: '/project' });
    const time = new Date(Date.now() + 1000).toISOString();
    const uploads: Message[][] = [];
    const mockCloud = () => {
        service.cloud.call = async <T>(endpoint: string, body: any): Promise<T> => {
            if (endpoint === 'get/status') return { status: 'completed', task_id: body.task_id } as T;
            assert.equal(endpoint, 'add/message');
            uploads.push(structuredClone(body.messages));
            return { success: true, task_id: 'receipt-' + uploads.length } as T;
        };
    };
    mockCloud();
    const capture = (messages: Message[]) => {
        service.store.startTurn(session.id, 'turn');
        service.store.capture(session.id, messages.map((message, i) => ({ sourceId: 'source-' + i,
            raw: { timestamp: time, message: { ...message, id: 'source-' + i, chat_time: time,
                ...(message.role === 'user' ? { source: { kind: 'user' } } : {}) } } })));
        service.store.finalizeTurn(session.id, 'turn');
    };
    return { get service() { return service; }, project, session, uploads, capture,
        reopen() { service.close(); service = new PluginService(home, { home, codexRoots: [] }); mockCloud(); } };
}

test('a Chinese round below 19000 tokens uploads despite exceeding 39000 UTF-8 bytes', async t => {
    const f = fixture(t);
    const text = '汉'.repeat(15000);
    f.capture([{ role: 'user', content: text }, { role: 'assistant', content: '完整回复' }]);
    await f.service.sync();
    assert.equal(f.uploads.length, 1);
    assert.equal(f.uploads[0]![0]!.content, text);
    assert.equal(f.service.store.batches()[0]!.status, 'accepted');
});

for (const history of [false, true]) test(`${history ? 'history' : 'live'} splits a long tool result without losing reasoning or tool evidence`, async t => {
    const f = fixture(t, 80), result = '工具结果中文'.repeat(70);
    f.capture([{ role: 'user', content: '问题' }, { role: 'assistant', content: '完整推理', reasoning_content: '额外推理' },
        { role: 'assistant', content: '', tool_calls: [{ id: 'call', type: 'function', function: { name: 'bash', arguments: '{"command":"pwd"}' } }] },
        { role: 'tool', content: result, tool_call_id: 'call' }, { role: 'assistant', content: '最终正文' }]);
    const raw = f.service.store.rows('SELECT * FROM traces ORDER BY id');
    if (history) {
        f.service.store.db.exec("UPDATE batches SET status='manual'; UPDATE bindings SET boundAt='2099-01-01T00:00:00.000Z'");
        f.service.deliveries.queueHistory(f.project.scopeId, ['space'], raw.map(row => ({ nativeSessionId: 'native', sourceId: String(row.sourceId) })));
    }
    await f.service.sync();
    const messages = f.uploads.flat();
    assert.ok(f.uploads.length > 1);
    assert.ok(f.uploads.every(messages => uploadTokens(messages) <= 80));
    assert.ok(messages.every(message => !Object.hasOwn(message, uploadFragmentKey)));
    assert.equal(messages.filter(message => message.role === 'tool').map(message => message.content).join(''), result);
    assert.equal(messages.flatMap(message => message.tool_calls ?? []).length, 1);
    assert.ok(JSON.stringify(messages).includes('完整推理'));
    assert.ok(JSON.stringify(messages).includes('额外推理'));
    assert.ok(JSON.stringify(messages).includes('最终正文'));
    assert.deepEqual(f.service.store.rows('SELECT * FROM traces ORDER BY id'), raw);
    const sent = f.uploads.length;
    f.service.deliveries.queueHistory(f.project.scopeId, ['space'], raw.map(row => ({ nativeSessionId: 'native', sourceId: String(row.sourceId) })));
    await f.service.sync();
    assert.equal(f.uploads.length, sent, 'completed fragments must cover the whole source on replay');
});

test('a partial live upload resumes after restart without resending accepted fragments or changing raw timestamps', async t => {
    const f = fixture(t, 60), text = '正文 推理 𠀀🧑‍💻\n'.repeat(100);
    f.capture([{ role: 'user', content: '问题' }, { role: 'assistant', content: text }]);
    f.service.deliveries.queueLive();
    const first = f.service.deliveries.nextPending()!;
    const accepted: Message[] = JSON.parse(String(first.messages));
    f.service.deliveries.update(first, { status: 'completed', attempts: 1, taskId: 'already-accepted' });
    const raw = f.service.store.rows('SELECT * FROM traces ORDER BY id');
    f.reopen();
    await f.service.sync();
    const all = [...accepted, ...f.uploads.flat()];
    assert.equal(all.filter(message => message.role === 'assistant').map(message => message.content).join(''), text);
    assert.deepEqual(f.service.store.rows('SELECT * FROM traces ORDER BY id'), raw);
    assert.equal(f.service.store.row('SELECT taskId FROM batch_deliveries WHERE batchId=?', first.batchId)?.taskId, 'already-accepted');
    assert.equal(f.service.deliveries.historyPending(f.project.scopeId, raw.map(row => ({ nativeSessionId: 'native', sourceId: String(row.sourceId) }))), 0);
});

test('late native output appends after queued fragments without rewriting or resending their bodies', async t => {
    const f = fixture(t, 20), text = '正文'.repeat(50);
    f.capture([{ role: 'user', content: '问题' }, { role: 'assistant', content: text }]);
    f.service.deliveries.queueLive();
    const frozen = f.service.store.rows("SELECT b.id,b.messages FROM batches b JOIN batch_deliveries d ON d.batchId=b.id ORDER BY b.rowid");
    const time = new Date(Date.now() + 1000).toISOString();
    f.service.store.capture(f.session.id, [{ sourceId: 'late', raw: { timestamp: time,
        message: { id: 'late', role: 'assistant', content: '迟到结尾', chat_time: time } } }]);
    await f.service.sync();
    assert.equal(f.uploads.flat().filter(message => message.role === 'assistant').map(message => message.content).join(''), text + '迟到结尾');
    for (const row of frozen) assert.equal(f.service.store.row('SELECT messages FROM batches WHERE id=?', String(row.id))?.messages, row.messages);
});

test('late output does not resend an uncertain fragment while the remaining fragments can continue', async t => {
    const f = fixture(t, 20), text = '甲'.repeat(80);
    f.capture([{ role: 'assistant', content: text }]);
    f.service.deliveries.queueLive();
    const first = f.service.deliveries.nextPending()!;
    const unknown: Message[] = JSON.parse(String(first.messages));
    f.service.deliveries.update(first, { status: 'sending', attempts: 1 });
    f.service.deliveries.update(first, { status: 'blocked', error: 'unknown acceptance' });
    const time = new Date(Date.now() + 1000).toISOString();
    f.service.store.capture(f.session.id, [{ sourceId: 'late', raw: { timestamp: time,
        message: { id: 'late', role: 'assistant', content: '迟到正文', chat_time: time } } }]);
    await f.service.sync();
    assert.equal(f.uploads.flat().map(message => message.content).join(''), '甲'.repeat(60) + '迟到正文');
    assert.ok(unknown.every(message => !f.uploads.flat().some(sent => sent.id === message.id)));
    assert.equal(f.service.store.row('SELECT acceptanceUnknown FROM batch_deliveries WHERE batchId=?', first.batchId)?.acceptanceUnknown, 1);
});

test('never-attempted legacy byte blocks recover but uncertain sends remain blocked', async t => {
    const f = fixture(t), text = '汉'.repeat(15000);
    f.capture([{ role: 'user', content: text }]);
    const batch = f.service.store.batches()[0]!;
    f.service.store.updateBatch(batch.id, { status: 'blocked', error: '整轮轨迹超出保守上传容量；完整内容已保留', spaceIds: null });
    await f.service.sync();
    assert.equal(f.uploads.length, 1);
    assert.equal(f.uploads[0]![0]!.content, text);
    f.service.store.db.prepare("UPDATE batches SET status='blocked',uploaded=0,attempts=1,error='整轮轨迹超出保守上传容量；完整内容已保留'").run();
    f.service.store.db.prepare("UPDATE batch_deliveries SET status='blocked',attempts=1,acceptanceUnknown=1").run();
    await f.service.sync();
    assert.equal(f.uploads.length, 1);
});

test('an explicit project add bypasses the automatic token budget and is not split', async t => {
    const f = fixture(t, 1);
    f.service.store.startTurn(f.session.id, 'active');
    t.mock.method(f.service, 'projectContext', async () => ({ agentType: 'deepseek-harness', nativeSessionId: 'native',
        nativeTurnId: 'active', cwd: '/project' }) as any);
    const text = '主动添加正文 '.repeat(100);
    const result = await addMemory(f.service, { context: 'fixture', text });
    assert.equal(result.status, 'ACCEPTED');
    assert.equal(f.uploads.length, 1);
    assert.equal(f.uploads[0]![0]!.content, text);
    assert.ok(uploadTokens(f.uploads[0]!) > 1);
});

test('a confirmed cloud token rejection splits smaller, preserves the refused snapshot and keeps every result', async t => {
    const f = fixture(t), text = '中文正文'.repeat(100);
    f.capture([{ role: 'assistant', content: text }]);
    const original = f.service.store.batches()[0]!, accepted: Message[][] = [], rejected: string[] = [];
    f.service.cloud.call = async <T>(endpoint: string, body: any): Promise<T> => {
        if (endpoint === 'get/status') return { status: 'completed', task_id: body.task_id } as T;
        if (uploadTokens(body.messages) > 110) {
            rejected.push(JSON.stringify(body.messages));
            throw Object.assign(new Error('Input token limit exceeded'), { httpStatus: 429, businessCode: 40305, uncertain: false });
        }
        accepted.push(body.messages);
        return { success: true, task_id: 'receipt-' + accepted.length } as T;
    };
    await f.service.sync();
    assert.ok(rejected.length > 0 && accepted.length > 1);
    assert.equal(accepted.flat().map(message => message.content).join(''), text);
    assert.deepEqual(f.service.store.batches().find(batch => batch.id === original.id)!.messages, original.messages);
    assert.ok(f.service.store.rows("SELECT * FROM batch_deliveries WHERE status='cancelled'").every(row => !row.acceptanceUnknown));
    const raw = f.service.store.rows('SELECT sourceId FROM traces');
    assert.equal(f.service.deliveries.historyPending(f.project.scopeId, raw.map(row => ({ nativeSessionId: 'native', sourceId: String(row.sourceId) }))), 0);
});

test('a server-rejected unbroken word can shrink without cutting Unicode or losing its original source', () => {
    const message: Message = { id: 'word', role: 'tool', tool_call_id: 'call', content: '🧑‍💻abcdefghij' };
    assert.equal(uploadTokens([message]), 1);
    const parts = splitRejectedUpload([{ message }], 39000);
    assert.equal(parts.length, 2);
    assert.deepEqual(restoreUploadFragments(parts.flat().map(row => row.message)), [message]);
});

test('ordinary cloud rate limiting keeps the frozen request and uses backoff rather than creating smaller uploads', async t => {
    const f = fixture(t);
    f.capture([{ role: 'user', content: '正文' }]);
    const original = f.service.store.batches()[0]!, bodies: unknown[] = [];
    f.service.cloud.call = async (_endpoint, body) => {
        bodies.push(body);
        throw Object.assign(new Error('rate limited'), { httpStatus: 429, businessCode: 40306, uncertain: false, retryAfterMs: 10000 });
    };
    await f.service.sync();
    assert.equal(bodies.length, 1);
    assert.equal(f.service.store.batches().length, 1);
    assert.deepEqual(f.service.store.batches()[0]!.messages, original.messages);
    assert.ok(Number(f.service.deliveries.nextPending()?.nextRunAt ?? f.service.store.row('SELECT nextRunAt FROM batch_deliveries')?.nextRunAt) > Date.now());
});

test('an indivisible oversized tool argument reports a visible block while retaining all original data', async t => {
    const f = fixture(t, 2);
    f.capture([{ role: 'assistant', content: '', tool_calls: [{ id: 'call', type: 'function',
        function: { name: 'run', arguments: '{"text":"无法无损拆开的工具参数"}' } }] }]);
    const original = f.service.store.batches()[0]!, raw = f.service.store.rows('SELECT * FROM traces');
    await f.service.sync();
    const batch = f.service.store.batches()[0]!;
    assert.equal(batch.status, 'blocked');
    assert.match(String(batch.error), /工具调用参数超过/);
    assert.deepEqual(batch.messages, original.messages);
    assert.deepEqual(f.service.store.rows('SELECT * FROM traces'), raw);
    assert.equal(f.uploads.length, 0);
});
