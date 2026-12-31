import assert from 'node:assert/strict';
import test from 'node:test';
import { restoreUploadFragments, uploadFragment } from '../../src/cloud/upload-capacity.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { profiles } from '../../src/adapters/registry.ts';
import type { Message } from '../../src/adapters/types.ts';
import { seedLegacyBatch, Store } from '../helpers/configured-service.ts';

const time = '2026-12-15T09:19:42.701Z';
const call = (id: string, name: string, args: unknown) =>
    ({ id, type: 'function', function: { name, arguments: JSON.stringify(args) } });
const assistant = (...tool_calls: unknown[]): Message => ({ role: 'assistant', content: '', tool_calls });
const result = (tool_call_id: string, content: string): Message => ({ role: 'tool', tool_call_id, content });
const success = (data: unknown, status = 'OK') => JSON.stringify({ ok: true, status, data, error: null });
const found = success({ content: 'READ_ONLY' }, 'FOUND');
const search = call('s', 'Bash', { command: 'memos search "question"' });
function rows(...messages: Message[]) {
    return messages.map((item, i) => {
        const message: Message = { ...item, chat_time: time };
        return { sourceId: 'source-' + i, nativeTurnId: 'turn', raw: { type: 'message', message }, message };
    });
}

test('all agents keep reads in SQLite and Viewer but exclude them from the first upload snapshot', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const records = rows(
        assistant(search), result('s', found),
        assistant(call('a', 'memos_list_topics', {}), call('b', 'mcp__memos__list_memories', { topic_id: 't', type: 'decision' })),
        result('b', success({ entry_detail_list: [{ content: 'decision' }] })),
        result('a', success({ spaces: [{ topic_detail_list: [{ id: 't' }] }] })),
        assistant(call('c', 'memos', { args: ['show', 'memory-id'] })),
        result('c', success({ id: 'memory-id', content: 'detail' })),
        assistant(call('d', 'CallMcpTool', { server: 'memos', toolName: 'get_source_messages', arguments: { conversation_id: 'previous' } })),
        result('d', success({ conversation_id: 'previous', messages: [{ role: 'user', content: 'original' }] })),
        { role: 'assistant', content: 'business answer' },
    );
    for (const { agentId: agentType } of profiles) {
        const session = store.registerSession({ agentType, nativeSessionId: 'native', cwd: process.cwd() });
        store.startTurn(session.id, 'turn');
        assert.equal(store.capture(session.id, records), records.length, agentType);
        seedLegacyBatch(store, session.id, 'turn');
        assert.equal(store.uploadTraces(session.id, records, 'receipt').length, records.length, agentType);
        const batch = store.row('SELECT messages FROM batches WHERE sessionId=?', session.id);
        assert.ok(batch, agentType);
        const uploaded: Message[] = JSON.parse(String(batch.messages));
        assert.deepEqual(uploaded.map(m => [m.content, m.chat_time]), [['business answer', time]], agentType);
        const stored = store.rows('SELECT message FROM traces WHERE sessionId=? ORDER BY id', session.id)
            .map(row => JSON.parse(String(row.message)));
        const [turn] = store.viewerSessionDetail(session.id, 1, 10).groups;
        assert.deepEqual(stored, records.map(row => row.message), agentType);
        assert.deepEqual(turn?.traces.map(row => row.message), stored, agentType);
    }
});

test('host wrappers and CLI text output identify reads, while binding keeps its action', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: process.cwd() });
    const project = (tool: unknown, body: string) => store.uploadTraces(session.id, rows(assistant(tool), result('s', body)));
    const shell = call('s', 'exec_command', { command: ['/bin/zsh', '-lc', 'MEMOS_PM_CODEX_CALL_ID=test memos search q'] });
    assert.deepEqual(project(shell, JSON.stringify({ exit_code: 0, content: found })), []);
    assert.deepEqual(project(call('s', 'run_command', { CommandLine: 'memos search q --format text' }), '{"content":"READ_ONLY"}'), []);
    const mcp = call('s', 'mcp__plugin_memos-project-memory_memos__get_memory', { memory_id: 'id' });
    assert.deepEqual(project(mcp, JSON.stringify({ success: { structuredContent: JSON.parse(success({ content: 'detail' })) } })), []);
    const bind = call('s', 'memos', { args: ['space', 'bind', '--space-id', 'A'] });
    const overview = success({ overview: 'Project memory overview\nmaterial' }, 'BOUND');
    assert.deepEqual(project(bind, overview).map(row => row.sourceId), ['source-0']);
});

test('mixed messages keep their text and all calls; only the independently matched result is dropped', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: process.cwd() });
    const mixed = assistant(search, call('other', 'Bash', { command: 'pwd' }));
    const input = rows({ ...mixed, content: 'Checking the project' }, result('other', found), result('s', found),
        { role: 'user', content: found }, { role: 'assistant', content: 'Project memory overview' });
    const original = structuredClone(input);
    const projected = store.uploadTraces(session.id, input);
    assert.deepEqual(input, original);
    assert.deepEqual(projected.map(row => row.sourceId), ['source-0', 'source-1', 'source-3', 'source-4']);
    for (const row of projected) {
        const { id, ...body } = row.message;
        assert.ok(id);
        assert.deepEqual(body, original.find(item => item.sourceId === row.sourceId)!.message);
    }
});

test('no deletion on missing, conflicting, foreign, empty, failed or mixed evidence', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: process.cwd() });
    const pair = rows(assistant(search), result('s', found));
    const keep = (records: typeof pair) => assert.equal(store.uploadTraces(session.id, records).length, records.length);
    keep([pair[1]!]);
    keep([pair[0]!, { ...pair[1]!, nativeTurnId: 'other' }]);
    keep(pair.map((r, i) => ({ ...r, originSessionId: 'owner' + i })));
    keep(rows(assistant(search), assistant(call('s', 'Bash', { command: 'pwd' })), result('s', found)));
    keep(rows(assistant(search), result('s', found), result('s', 'another result')));
    for (const body of [success({ content: '' }, 'EMPTY'), '{"ok":false,"status":"UNAVAILABLE","data":null}', 'before\n' + found + '\nafter'])
        keep(rows(assistant(search), result('s', body)));
    keep(rows(assistant(search), result('s', '{"content":"string"}')));
    const plain = call('s', 'Bash', { command: 'memos search q --format text' });
    for (const error of [{ is_error: true, content: 'Error' }, { status: 'failed', exit_code: 1, content: 'Error' }])
        for (const tool of [search, plain]) keep(rows(assistant(tool), result('s', JSON.stringify(error))));
    for (const tool of [
        call('s', 'mcp__other__search_project_memory', { query: 'q' }), call('s', 'memos', { args: ['add', 'note'] }),
        call('s', 'memos', { args: ['status', 'id'] }), call('s', 'Bash', { command: 'memos search q && pwd' }),
        call('s', 'Bash', { command: 'rg "memos search" src' }), call('s', 'Bash', { command: 'memos search --help' }),
    ]) keep(rows(assistant(tool), result('s', found)));
});

test('history packing never splits a removed large read or queues an empty turn', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const deliveries = new Deliveries(store);
    store.setSpaceDomains('http://fixture', 'A', ['编程']);
    const { scopeId } = store.bindProject('project', '/project', 'A', 'http://fixture', 'pi');
    store.db.prepare('UPDATE agent_capture_periods SET startedAt=?').run('2026-12-01T00:00:00.000Z');
    store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2026-12-16T00:00:00.000Z', scopeId);
    const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: '/project' });
    const turn = store.startTurn(session.id, 'turn', false);
    const records = rows(assistant(search), result('s', success({ content: 'word '.repeat(store.uploadMaxTokens + 1) }, 'FOUND')),
        { role: 'assistant', content: 'business answer' });
    assert.equal(store.capture(session.id, records), records.length);
    store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(time, turn.id);
    const catalog = records.map(({ sourceId }) => ({ nativeSessionId: 'native', sourceId }));
    const pack = (items: typeof catalog) => [...deliveries.sessionHistoryBatches(scopeId, 'A', 'native', items)].filter(id => typeof id === 'string');
    assert.equal(pack(catalog.slice(0, 2)).length, 0);
    const ids = pack(catalog);
    assert.equal(ids.length, 1);
    assert.deepEqual(store.batch(ids[0]!)!.messages.map(m => m.content), ['business answer']);
});

test('first claim reprojects a legacy live snapshot, retries retain the exact attempted body', t => {
    for (const attempts of [0, 1]) {
        const store = new Store(':memory:');
        t.after(() => store.close());
        const deliveries = new Deliveries(store);
        store.bindProject('project', '/project', 'A', 'http://fixture', 'pi');
        const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: '/project' });
        // Seed a pre-upgrade queue with the original call, result and answer.
        const project = store.uploadTraces.bind(store);
        const legacy = t.mock.method(store, 'uploadTraces', (id: string, records: ReturnType<typeof rows>) => project(id, records, 'receipt'));
        store.startTurn(session.id, 'turn');
        const input = rows(assistant(search), result('s', found), { role: 'assistant', content: 'business answer' });
        for (const row of input) row.message.chat_time = new Date(Date.now() + 1000).toISOString();
        store.capture(session.id, input);
        seedLegacyBatch(store, session.id, 'turn');
        deliveries.queueLive();
        store.db.exec('UPDATE batches SET messageTraceIds=NULL');
        legacy.mock.restore();
        const [delivery] = deliveries.pending();
        assert.ok(delivery);
        const original = store.batch(delivery.batchId)!.messages;
        assert.deepEqual(original.map(m => m.content), ['', found, 'business answer']);
        if (attempts) deliveries.update(delivery, { attempts });
        const ready = deliveries.ready(delivery);
        assert.ok(ready);
        assert.deepEqual(JSON.parse(String(ready.messages)), attempts ? original : original.slice(-1));
    }
});

test('only a direct echo or confirmed nonempty truncated read is excluded', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: process.cwd() });
    const echo = { id: 's', type: 'function', function: { name: 'exec', arguments: 'text(await tools.exec_command({cmd:`memos search q`}))' } };
    const header = { type: 'input_text', text: 'Script completed\nWall time 1.2 seconds\nOutput:\n' };
    const block = { type: 'input_text', text: JSON.stringify({ exit_code: 0, output: found }) };
    const project = (tool: unknown, content: string) => store.uploadTraces(session.id, rows(assistant(tool), result('s', content)));
    assert.equal(project(echo, JSON.stringify([header, block])).length, 0);
    assert.equal(project(echo, JSON.stringify([header, block, { type: 'input_text', text: 'business' }])).length, 2);
    const truncated = '{"ok":true,"status":"FOUND","data":{"project_detail_list":{"topics":[{"id":"abc... saved output';
    assert.equal(project(search, truncated).length, 0);
    assert.equal(project(search, truncated.split('[{')[0] + '... saved output').length, 2);
    assert.equal(project(search, found.replace('FOUND', 'EMPTY')).length, 2);
});

test('only a complete host wrapper with a successful nonempty search preview counts as a read', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: process.cwd() });
    const preview = (body: string) => '<persisted-output>\nOutput too large (40KB). Full output saved to: /fixture\n\nPreview (first 2KB):\n'
        + body + '\n...\n</persisted-output>';
    const body = '{"ok":true,"status":"FOUND","data":{"content":"READ_ONLY';
    const project = (text: string, tool = search) => store.uploadTraces(session.id, rows(assistant(tool), result('s', text)));
    assert.equal(project(preview(body)).length, 0);
    const mcp = call('s', 'mcp__memos__search_project_memory', { query: 'question' });
    assert.equal(project(preview('{"ok":true,"status":"FOUND","data":{"project_detail_list":{"topics":[{"id":"t'), mcp).length, 0);
    for (const text of [body, preview(body.replace('FOUND', 'EMPTY')), preview(body.replace('READ_ONLY', '"')),
        'business\n' + preview(body), preview(body) + '\nbusiness']) assert.equal(project(text).length, 2);
    assert.equal(project(preview(body), call('s', 'Bash', { command: 'cat file' })).length, 2);
});

for (const split of [false, true]) test('two Spaces reuse the filtered snapshot with mixed results, split=' + split, t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const deliveries = new Deliveries(store);
    const { scopeId } = store.bindProject('project', '/project', 'A', 'http://fixture', 'pi');
    store.bind(scopeId, 'B', 'http://fixture');
    const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: '/project' });
    store.startTurn(session.id, 'turn');
    const input = rows(assistant(search), assistant(call('b', 'Bash', { command: 'pwd' })),
        { role: 'user', content: [
            { type: 'tool_result', tool_use_id: 's', content: found },
            { type: 'tool_result', tool_use_id: 'b', content: '/project' },
            { type: 'text', text: 'extra context' },
        ] },
        { role: 'assistant', content: split ? 'answer '.repeat(store.uploadMaxTokens + 1) : 'answer' });
    for (const row of input) row.message.chat_time = new Date(Date.now() + 1000).toISOString();
    store.capture(session.id, input);
    seedLegacyBatch(store, session.id, 'turn');
    const [snapshot] = store.batches();
    assert.ok(snapshot);
    assert.equal(snapshot.messages.length, 4);
    assert.ok(!JSON.stringify(snapshot.messages).includes('READ_ONLY'));
    const [, commandId, mixedId, answerId] = store.rows('SELECT id FROM traces ORDER BY id').map(row => row.id);
    const owners = new Map(snapshot.messages.map(m => [m.id, m.tool_calls ? commandId : m.role === 'assistant' ? answerId : mixedId]));
    assert.deepEqual(JSON.parse(snapshot.messageTraceIds!), snapshot.messages.map(m => owners.get(m.id)));
    const projection = t.mock.method(store, 'uploadTraces');
    deliveries.queueLive();
    const pending = deliveries.pending();
    for (const space of ['A', 'B']) {
        const jobs = pending.filter(job => job.spaceId === space);
        assert.equal(jobs.length > 1, split);
        const messages = jobs.flatMap(job => {
            const batch = store.batch(job.batchId)!;
            assert.ok(!String(job.messages).includes('READ_ONLY'));
            assert.deepEqual(JSON.parse(batch.messageTraceIds!), batch.messages.map(m =>
                owners.get(uploadFragment(m)?.source.id ?? m.id)));
            const claimed = deliveries.ready(job);
            assert.ok(claimed);
            deliveries.update(claimed, { status: 'accepted', attempts: 1, taskId: 'task-' + space + job.batchId });
            return JSON.parse(String(claimed.messages)) as Message[];
        });
        assert.equal(new Set(messages.map(message => message.id)).size, messages.length);
        assert.deepEqual(restoreUploadFragments(messages), snapshot.messages);
    }
    deliveries.queueLive();
    assert.deepEqual(deliveries.pending(), []);
    assert.equal(projection.mock.callCount(), 0);
});

test('a late read result refreshes the unsent body and its exact source links together', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const deliveries = new Deliveries(store);
    store.bindProject('project', '/project', 'A', 'http://fixture', 'pi');
    const session = store.registerSession({ agentType: 'pi', nativeSessionId: 'native', cwd: '/project' });
    store.startTurn(session.id, 'turn');
    const input = rows(assistant(search), { role: 'assistant', content: 'first' },
        result('s', found), { role: 'assistant', content: 'late' });
    for (const row of input) row.message.chat_time = new Date(Date.now() + 1000).toISOString();
    store.capture(session.id, input.slice(0, 2));
    seedLegacyBatch(store, session.id, 'turn');
    deliveries.queueLive();
    const [queued] = deliveries.pending();
    assert.ok(queued);
    store.capture(session.id, input.slice(2));
    const project = t.mock.method(store, 'uploadTraces');
    const claimed = deliveries.ready(queued);
    assert.ok(claimed);
    assert.deepEqual(JSON.parse(String(claimed.messages)).map((m: Message) => m.content), ['first', 'late']);
    const links = store.rows('SELECT traceId FROM batch_traces WHERE batchId=? ORDER BY traceId', claimed.batchId);
    const expected = store.rows("SELECT id FROM traces WHERE sourceId IN (source_key('source-1'),source_key('source-3')) ORDER BY id");
    assert.deepEqual(links.map(r => r.traceId), expected.map(r => r.id));
    deliveries.update(claimed, { status: 'accepted', attempts: 1, taskId: 'accepted' });
    deliveries.queueLive();
    assert.deepEqual(deliveries.pending(), []);
    assert.equal(project.mock.callCount(), 0);
});
