import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { appendFile, mkdtemp, mkdir, writeFile, rename, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { PluginService } from '../helpers/configured-service.ts';
import { parseCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';
import { codexReaderVersion } from '../../src/adapters/codex-cli/types.ts';
import { normalizeHook } from '../../src/adapters/_shared/hooks.ts';

const row = (type: string, payload: object, ordinal: number, day = 1) => ({ type, payload, ordinal, timestamp: `2026-01-${String(day).padStart(2,'0')}T00:00:${String(ordinal).padStart(2,'0')}.000Z` });
const meta = (id: string, cwd: string, day = 1, extra = {}) => row('session_meta', { id, cwd, source: 'cli', ...extra }, 0, day);
const start = (id: string, n = 1, day = 1, extra = {}) => row('event_msg', { type: 'task_started', turn_id: id, root_turn_id: id, ...extra }, n, day);
const message = (id: string, role: string, content: string, n: number, day = 1) => row('response_item', { type: 'message', id, role, content, phase: role === 'assistant' ? 'final_answer' : undefined }, n, day);
const end = (id: string, n: number, day = 1) => row('event_msg', { type: 'task_complete', turn_id: id }, n, day);
const jsonl = (rows: unknown[]) => rows.map(x => JSON.stringify(x)).join('\n') + '\n';

async function fixture(t: any) {
    const dir = await mkdtemp(join(tmpdir(), 'pm-codex-capture-'));
    const sources = join(dir, 'sessions'), project = join(dir, 'project');
    await mkdir(sources); await mkdir(project);
    await mkdir(join(dir, '.codex'));
    const native = new DatabaseSync(join(dir, '.codex/.codex-global-state.sqlite'));
    native.exec(`CREATE TABLE settings(scope TEXT,key TEXT,value TEXT);
        INSERT INTO settings VALUES('global','thread-project-assignments','{"parent":{"projectKind":"local","projectId":"fixture"},"session":{"projectKind":"local","projectId":"fixture"}}');`);
    native.prepare("INSERT INTO settings VALUES('global','local-projects',?)").run(JSON.stringify({fixture:{name:'Fixture',rootPaths:[project]}}));
    native.close();
    const service = new PluginService(join(dir, 'data'), { home: dir, codexRoots: [sources] });
    service.store.bindProject('Fixture', project, 'space', service.config.value.baseUrl, 'codex-cli', '', false, service.store.codexProjects.project('fixture'));
    service.store.db.exec("UPDATE agent_capture_periods SET startedAt='2025-01-01T00:00:00.000Z'; UPDATE capture_windows SET startedAt='2025-01-01T00:00:00.000Z'; UPDATE bindings SET boundAt='2025-01-01T00:00:00.000Z'");
    t.after(async () => { if (service.store.db.isOpen) service.close(); await rm(dir, { recursive: true, force: true }); });
    return { dir, sources, project, service };
}

test('late child source completes its parent round and cannot create another visible session', async t => {
    const { sources, project, service } = await fixture(t);
    const parent = join(sources,'rollout-parent.jsonl');
    await writeFile(parent,jsonl([meta('parent',project),start('root'),message('u','user','delegate',2),
        row('response_item',{type:'function_call',id:'spawn',call_id:'spawn',name:'collaboration.spawn_agent',arguments:'{"task_name":"worker"}'},3),
        row('response_item',{type:'function_call_output',id:'spawn-result',call_id:'spawn',output:'{"agent_id":"child","task_name":"/root/worker"}'},4),
        message('a','assistant','parent answer',8),end('root',9)]));
    await service.event(await normalizeHook('codex-cli',{session_id:'parent',turn_id:'root',cwd:project,transcript_path:parent,hook_event_name:'Stop'}));
    assert.equal(service.store.batches().length,0);
    const child=join(sources,'rollout-child.jsonl');
    await writeFile(child,jsonl([meta('child','/temporary-worktree',1,{parent_thread_id:'parent',agent_path:'/root/worker',source:{subagent:{thread_spawn:{parent_thread_id:'parent'}}},subagent_history_start_ordinal:1}),
        start('child-turn',1,1,{root_turn_id:'root',turn_attribution:{parent_turn_id:'root',root_turn_id:'root'}}),message('cu','user','delegation',5),message('ca','assistant','child result',6),end('child-turn',7)]));
    await service.codex.flush(true);
    const sessions=service.store.state().sessions;
    assert.equal(sessions.length,1);
    assert.equal(sessions[0]!.nativeSessionId,'parent');
    const detail=service.store.sessionDetail(String(sessions[0]!.id),1,10,'turn');
    assert.equal(detail.total,1);
    assert.equal(detail.groups![0]!.traces.length,6);
    assert.equal(service.store.batches().length,1);
    assert.deepEqual(service.store.batches()[0]!.messages.map(message => message.chat_time),
        [2, 3, 4, 5, 6, 8].map(ordinal => row('', {}, ordinal).timestamp));
    const archive = join(sources, 'relocated');
    await mkdir(archive);
    await rename(parent, join(archive, 'rollout-parent.jsonl'));
    await rename(child, join(archive, 'rollout-child.jsonl'));
    await service.codex.flush(true);
    assert.equal(service.store.rows('SELECT captureStatus FROM codex_rounds')[0]!.captureStatus, 'complete', JSON.stringify(service.store.rows('SELECT * FROM codex_rounds')));
    assert.equal(service.store.sessionDetail(String(sessions[0]!.id),1,10,'turn').groups![0]!.traces.length,6);
    assert.equal(service.store.rows('SELECT * FROM codex_sources WHERE path IN (?,?)',parent,child).length,0);
    await service.codex.flush(true);
    assert.equal(service.store.rows('SELECT * FROM codex_sources WHERE path IN (?,?)',parent,child).length,0, 'retired readers stay retired on later polling');
});

const turnRows = (project: string) => [
    meta('session', project), start('turn'), message('user', 'user', 'question', 2),
    message('answer', 'assistant', 'answer', 3), end('turn', 4),
];

async function childReceipts(t: TestContext) {
    const { service: { codex, store }, sources, project } = await fixture(t);
    const child = join(sources, 'rollout-child.jsonl');
    await writeFile(join(sources, 'rollout-session.jsonl'), jsonl(turnRows(project)));
    await writeFile(join(sources, 'rollout-parent.jsonl'), jsonl([meta('parent', project), start('root'),
        message('u', 'user', 'question', 2), message('a', 'assistant', 'answer', 8), end('root', 9)]));
    await writeFile(child, jsonl([meta('child', project, 1, { parent_thread_id: 'parent' }),
        start('child-turn', 3, 1, { root_turn_id: 'root' }), message('result', 'assistant', 'done', 4), end('child-turn', 5)]));
    await codex.flush(true);
    assert.ok(store.row("SELECT 1 FROM codex_execution_map WHERE nativeSessionId='child' AND nativeTurnId='child-turn'"));
    const notify = (nativeSessionId: string, raw: object) => codex.enqueue({ agentType: 'codex-cli', nativeSessionId,
        nativeTurnId: 'child-turn', cwd: project, event: 'trace-available', raw: { hook_event_name: 'PostToolUse', ...raw } });
    const status = (id: string) => store.row('SELECT status FROM codex_receipts WHERE id=?', id)?.status;
    return { codex, store, child, notify, status };
}

test('Codex acknowledges child notices only for the exact child execution and owner without replaying old work', async t => {
    const { codex, store, notify, status } = await childReceipts(t);
    const snapshot = () => [store.rows('SELECT id,sourceId FROM traces ORDER BY id'), store.rows('SELECT id,messages FROM batches ORDER BY id')];
    const before = snapshot();
    const old = notify('parent', { agent_id: 'child' });
    store.db.prepare("UPDATE codex_receipts SET error='waiting' WHERE id=?").run(old);
    const fresh = notify('parent', { agentId: 'child', hook_event_name: 'SubagentStop' });
    const wrongOwner = notify('session', { agent_id: 'child' });
    const wrongChild = notify('parent', { agent_id: 'other' });
    const missing = notify('parent', {});
    const conflict = notify('parent', { agent_id: 'child', agentId: 'other' });
    await codex.flush();
    assert.equal(status(fresh), 'processed');
    assert.equal(status(old), 'pending');
    await codex.flush(true);
    assert.equal(status(old), 'processed');
    for (const id of [wrongOwner, wrongChild, missing, conflict]) assert.equal(status(id), 'pending');
    assert.deepEqual(snapshot(), before);
});

test('Codex does not acknowledge a child notice from a stale mapping when its source is unreadable', async t => {
    const { codex, child, notify, status } = await childReceipts(t);
    const hidden = child + '.offline';
    await rename(child, hidden);
    const id = notify('parent', { agent_id: 'child' });
    await codex.flush();
    assert.equal(status(id), 'pending');
    await rename(hidden, child);
    await codex.flush(true);
    assert.equal(status(id), 'processed');
});

test('capture stores host message and tool times separately from the time of collection', async t => {
    const { service, sources, project } = await fixture(t);
    const user = message('u', 'user', 'run a command', 2);
    const userTime = '2026-01-01T00:00:01.800Z';
    Object.assign(user.payload, { internal_chat_message_metadata_passthrough: { create_time: userTime } });
    const started = Date.parse('2026-01-01T00:00:03.100Z'), completed = started + 900;
    const tool = row('event_msg', { type: 'item_completed', started_at_ms: started, completed_at_ms: completed,
        item: { type: 'CommandExecution', id: 'cmd', command: 'pwd', aggregated_output: '/project' } }, 5);
    const path = join(sources, 'rollout-clocks.jsonl');
    await writeFile(path, jsonl([meta('session', project), user, start('turn'), tool, message('a','assistant','done',5), end('turn', 6)]));
    const before = Date.now();
    await service.codex.flush(true);
    const rows = service.store.rows("SELECT createdAt,message FROM traces ORDER BY json_extract(message,'$.chat_time')");
    assert.deepEqual(rows.map(row => JSON.parse(String(row.message)).chat_time),
        [userTime, new Date(started).toISOString(), new Date(completed).toISOString(),'2026-01-01T00:00:05.000Z']);
    assert.ok(rows.every(row => Date.parse(String(row.createdAt)) >= before && Date.parse(String(row.createdAt)) <= Date.now()));
    const checkpoint = JSON.parse(String(service.store.row('SELECT state FROM codex_sources WHERE path=?', path)!.state));
    for (const record of checkpoint.parser.snapshot.turns[0].records) {
        assert.equal(/"(timestamp|create_time|chat_time|started_at_ms|completed_at_ms)":/.test(JSON.stringify(record.raw)), false);
    }
    assert.deepEqual(service.store.batches()[0]!.messages.map(message => message.chat_time),
        [userTime, new Date(started).toISOString(), new Date(completed).toISOString(),'2026-01-01T00:00:05.000Z']);
});

test('a readable replacement with missing history cannot retire its original source', async t => {
    const { service, sources, project } = await fixture(t);
    const original = join(sources, 'rollout-live.jsonl'), archive = join(sources, 'rollout-archive.jsonl');
    const rows = turnRows(project);
    await writeFile(original, jsonl(rows));
    await service.codex.flush(true);
    await rm(original);
    await writeFile(archive, jsonl([rows[0], rows[1], rows[2], rows[4]]));
    await service.codex.flush(true);
    assert.ok(service.store.row('SELECT error FROM codex_sources WHERE path=?', original)?.error);
    assert.ok(service.store.row('SELECT 1 FROM codex_sources WHERE path=?', archive));
    assert.equal(service.store.rows('SELECT * FROM codex_event_sources WHERE sourcePath=?', original).length, 2);
});

test('closing while a rollout read is in flight leaves the incomplete batch uncommitted', async t => {
    const { service, sources, project, dir } = await fixture(t);
    const path = join(sources, 'rollout-in-flight.jsonl');
    await writeFile(path, jsonl(turnRows(project)));

    // Closing while the read-only Worker is running must discard its reply.
    const capture = service.codex as unknown as { read(force: boolean): Promise<unknown> };
    const read = capture.read.bind(capture);
    t.mock.method(capture, 'read', (force: boolean) => {
        const pending = read(force);
        queueMicrotask(() => service.close());
        return pending;
    });
    await service.codex.flush(true);
    await service.stop();
    assert.equal(service.store.db.isOpen, false);

    const reopened = new PluginService(join(dir, 'data'), { home: dir, codexRoots: [sources] });
    try {
        assert.equal(reopened.store.row('SELECT 1 FROM codex_sources WHERE path=?', path), undefined);
        assert.equal(reopened.store.rows('SELECT id FROM traces').length, 0);
        await reopened.codex.flush(true);
        assert.equal(reopened.store.rows('SELECT id FROM traces').length, 2);
    } finally { reopened.close(); }
});

test('Codex task completion without a root answer remains local until the source is complete', async t=>{
    const {service,project,sources} = await fixture(t);
    const path = join(sources,'rollout-missing-answer.jsonl');
    const begin = [meta('session',project),start('turn'),message('u','user','question',2)];
    await writeFile(path,jsonl([...begin,end('turn',4)]));
    await service.codex.flush(true);
    assert.equal(service.store.batches().length,0);
    assert.match(String(service.store.row('SELECT gaps FROM codex_rounds')?.gaps),/root_assistant_missing/);
    await writeFile(path,jsonl([...begin,message('answer','assistant','done',3),end('turn',4)]));
    await service.codex.flush(true);
    assert.deepEqual(service.store.batches()[0]?.messages.map(r=>r.content),['question','done']);
});

test('Codex independently admits search, MCP failure and mirrored waits while a new item still blocks its own round', async t => {
    const { service, sources, project } = await fixture(t);
    const path = join(sources, 'rollout-protocol.jsonl');
    const done = (item: object, n: number) => row('event_msg', { type: 'item_completed', item,
        started_at_ms: Date.parse(row('', {}, n).timestamp), completed_at_ms: Date.parse(row('', {}, n + 1).timestamp) }, n + 1);
    const rows = [
        meta('session', project), start('known'), message('u', 'user', 'look up', 2),
        done({ type: 'Extension', kind: 'web.search', id: 'web', action: { type: 'search', query: 'x' }, query: 'x', results: [{ title: 'found' }] }, 3),
        done({ type: 'McpToolCall', id: 'm', server: 'a', tool: 'b', arguments: {}, status: 'failed', error: { message: 'denied' } }, 5),
        row('response_item', { type: 'function_call', namespace: 'collaboration', name: 'wait_agent', arguments: '{}', call_id: 'w' }, 7),
        done({ type: 'CollabAgentToolCall', id: 'w', tool: 'wait', status: 'completed', agents_states: {} }, 8),
        row('response_item', { type: 'function_call_output', call_id: 'w', output: 'done' }, 10),
        message('a', 'assistant', 'answer', 11), end('known', 12),
        start('unknown', 13), message('u2', 'user', 'another', 14),
        done({ type: 'Extension', kind: 'future.kind', id: 'unknown' }, 15), message('a2', 'assistant', 'reply', 17), end('unknown', 18),
    ];
    await writeFile(path, jsonl(rows));
    await service.codex.flush(true);
    await service.codex.flush(true);
    const rounds = service.store.rows('SELECT captureStatus,gaps FROM codex_rounds ORDER BY startedAt');
    assert.deepEqual(rounds.map(r => r.captureStatus), ['complete', 'incomplete']);
    assert.match(String(rounds[1]!.gaps), /unknown_response:Extension/);
    const batches = service.store.batches();
    assert.equal(batches.length, 1);
    assert.deepEqual(batches[0]!.messages.map(m => m.chat_time), [2, 3, 4, 5, 6, 7, 10, 11].map(n => row('', {}, n).timestamp));
    assert.equal(batches[0]!.messages.filter(m => m.role === 'tool').length, 3);
    assert.match(JSON.stringify(batches[0]!.messages), /denied/);
    const scope = service.store.memory.all().find(scope => scope.agentType === 'codex-cli')!;
    const cutoff = row('', {}, 19).timestamp;
    const selected = await service.history.selectTurns(scope.id, row('', {}, 0).timestamp, cutoff, 5);
    assert.deepEqual(selected.turns.map(turn => turn.turnKey), ['known']);
    const history = await service.history.materializeSelected(scope.id, selected.turns, cutoff);
    assert.equal(history.skipped, 0);
    const times = history.records.map(r => service.store.row("SELECT json_extract(message,'$.chat_time') AS time FROM traces WHERE sourceId=?", r.sourceId)?.time);
    assert.deepEqual(times, batches[0]!.messages.map(m => m.chat_time));
});

test('one native call and output per mirrored display item reaches the completed upload once', async t => {
    const { sources, project, service } = await fixture(t);
    const displays = [{ type: 'Extension', kind: 'future.action', id: 'one' },
        { type: 'CollabAgentToolCall', tool: 'future_action', id: 'two' }];
    await writeFile(join(sources, 'rollout-mirrors.jsonl'), jsonl([meta('session', project), start('t'),
        message('u', 'user', 'test', 2), ...displays.flatMap((item, i) => [
            row('response_item', { type: 'function_call', call_id: item.id, name: 'action', arguments: '{}' }, 3 + i * 3),
            row('event_msg', { type: 'item_completed', item }, 4 + i * 3),
            row('response_item', { type: 'function_call_output', call_id: item.id, output: 'result' }, 5 + i * 3),
        ]), message('a', 'assistant', 'done', 9), end('t', 10)]));
    await service.codex.flush(true);
    await service.codex.flush(true);
    assert.equal(service.store.row('SELECT captureStatus FROM codex_rounds')!.captureStatus, 'complete');
    const batches = service.store.batches();
    assert.equal(batches.length, 1);
    assert.deepEqual(batches[0]!.messages.map(m => m.chat_time), [2, 3, 5, 6, 8, 9].map(n => row('', {}, n).timestamp));
});

test('Codex captures a failed command without stdout and updates one pending result when details arrive', async t => {
    const { sources, project, service } = await fixture(t);
    const path = join(sources, 'rollout-no-output.jsonl');
    const search = { type: 'file_search_call', id: 'search', status: 'failed', queries: ['term'] };
    await writeFile(path, jsonl([meta('session', project), start('t'), message('u', 'user', 'test', 2),
        row('event_msg', { type: 'item_completed', item: { type: 'CommandExecution', id: 'cmd', command: 'false',
            status: 'failed', exit_code: 1 }, started_at_ms: Date.parse(row('', {}, 3).timestamp),
            completed_at_ms: Date.parse(row('', {}, 4).timestamp) }, 5),
        row('response_item', search, 6), message('a', 'assistant', 'done', 7), end('t', 8)]));
    const results = async () => {
        await service.codex.flush(true);
        const batches = service.store.batches();
        assert.equal(batches.length, 1);
        return batches[0]!.messages.filter(m => m.role === 'tool');
    };
    const first = await results();
    assert.deepEqual(first.map(m => [m.tool_call_id, m.chat_time, JSON.parse(String(m.content))]), [
        ['cmd', row('', {}, 4).timestamp, { status: 'failed', exit_code: 1, content: '' }],
        ['search', row('', {}, 6).timestamp, { status: 'failed', content: '' }],
    ]);
    await appendFile(path, jsonl([row('response_item', { ...search, results: [{ text: 'partial' }] }, 9)]));
    const updated = await results();
    assert.deepEqual(updated.map(m => m.id), first.map(m => m.id));
    assert.equal(updated[1]!.chat_time, row('', {}, 9).timestamp);
    assert.deepEqual(JSON.parse(String(updated[1]!.content)), { status: 'failed', content: '[{"text":"partial"}]' });
    assert.deepEqual(await results(), updated);
});

test('recovered executions use the same live and history evidence without a second batch after reparse', async t => {
    const { service, sources, project } = await fixture(t);
    const path = join(sources, 'rollout-recovered.jsonl');
    const item = { type: 'Extension', kind: 'new.lookup', toolCallId: 'lookup', args: { key: 'private-input' }, results: [], success: true };
    const rows = [meta('session', project), start('t'), message('u', 'user', 'question', 2),
        row('event_msg', { type: 'item_completed', item, started_at_ms: Date.parse(row('', {}, 3).timestamp),
            completed_at_ms: Date.parse(row('', {}, 4).timestamp) }, 4),
        message('answer', 'assistant', 'done', 5), end('t', 6)];
    await writeFile(path, jsonl(rows));
    await service.codex.flush(true);
    const batch = service.store.batches()[0]!;
    assert.deepEqual(batch?.messages.map(m => m.chat_time), [2, 3, 4, 5].map(n => row('', {}, n).timestamp));
    assert.equal(batch.messages[2]?.tool_call_id, 'lookup');
    const scope = service.store.memory.all().find(s => s.agentType === 'codex-cli')!;
    const cutoff = row('', {}, 8).timestamp;
    const selected = await service.history.selectTurns(scope.id, row('', {}, 0).timestamp, cutoff, 5);
    const history = await service.history.materializeSelected(scope.id, selected.turns, cutoff);
    assert.equal(history.skipped, 0);
    assert.equal(history.records.length, 4);
    service.store.db.prepare("UPDATE codex_sources SET state=json_set(state,'$.version',9),updatedAt=? WHERE path=?").run('2026-01-01T00:01:00Z', path);
    await service.codex.flush(true);
    assert.deepEqual(service.store.batches().map(b => b.id), [batch.id]);
    const notes = service.store.rows("SELECT message FROM diagnostics WHERE message LIKE '%codex-cli%L1%'");
    assert.equal(notes.length, 1);
    assert.doesNotMatch(JSON.stringify(notes), /private-input/);
});

test('Codex reader upgrade recovers a blocked round once and keeps live and historical projections identical', async t => {
    const { service, sources, project } = await fixture(t);
    const { store, deliveries } = service;
    const path = join(sources, 'rollout-auxiliary.jsonl');
    const call = row('response_item', {type:'function_call', namespace:'collaboration', name:'send_message',
        arguments:'{"target":"worker","message":"PRIVATE"}',call_id:'m'}, 3);
    const mirror = row('event_msg',{type:'item_completed',item:{type:'CollabAgentToolCall',tool:'send_message',
        id:'m',receiver_thread_ids:['worker'],status:'completed',prompt:'PRIVATE'}},4);
    const result = row('response_item',{type:'function_call_output',call_id:'m',output:'{"status":"completed","body":"PRIVATE"}'},5);
    const rows = [meta('session', project), start('t'), message('u','user','question',2), call, mirror, mirror, mirror, result,
        row('dynamic_tools_updated',{tools:['PRIVATE']},6), row('inter_agent_communication',{content:'PRIVATE'},7),
        row('retained_context',{type:'verified_answer',questions:['PRIVATE']},8),
        row('realtime_item',{type:'frame',audio:'PRIVATE'},9), row('event_msg',{type:'new_ui_notification',text:'PRIVATE'},10),
        row('response_item',{type:'function_call_output',name:'browser_tabs',id:'m',namespace:'agent',output:'PRIVATE'},11),
        row('event_msg',{type:'item_completed',item:{type:'FunctionCallOutput',id:'o',name:'build',output:'PRIVATE'}},12),
        message('a','assistant','done',13),end('t',14)];
    await writeFile(path,jsonl(rows));
    await service.codex.flush(true);
    const first = store.batches()[0]!;
    assert.equal(first.messages.length,4);
    assert.deepEqual(first.messages.map(m => m.chat_time),[2,3,5,13].map(n => row('',{},n).timestamp));
    const request = deliveries.request(first.sessionId,'space',first.messages);
    assert.doesNotMatch(JSON.stringify(request), /PRIVATE/);
    assert.match(JSON.stringify(request), /worker/);
    const sourceIds = () => store.rows('SELECT sourceId FROM traces ORDER BY id').map(r => r.sourceId);
    const ids = sourceIds();
    assert.equal(ids.length,4);
    store.db.exec(`UPDATE codex_sources SET state=json_set(state,'$.version',12),updatedAt='2026-01-02';
        UPDATE codex_execution_sources SET gaps='["unresolved_tool_pair:11"]';
        UPDATE codex_rounds SET captureStatus='incomplete',gaps='["unresolved_tool_pair:11"]';
        UPDATE batches SET status='blocked'`);
    for (let i=0;i<3;i++) await service.codex.flush(true);
    assert.equal(store.row("SELECT json_extract(state,'$.version') AS v FROM codex_sources")!.v,codexReaderVersion);
    assert.deepEqual(store.batches().map(b => [b.id,b.status,b.messages]),[[first.id,first.status,first.messages]]);
    assert.equal(store.row('SELECT captureStatus FROM codex_rounds')!.captureStatus,'complete');
    const scope = store.memory.all().find(s => s.agentType === 'codex-cli')!;
    const cutoff = row('',{},20).timestamp;
    const selection = await service.history.selectTurns(scope.id,row('',{},0).timestamp,cutoff,5);
    const history = await service.history.materializeSelected(scope.id,selection.turns,cutoff);
    assert.deepEqual(history.records.map(r => r.sourceId),ids);
    assert.deepEqual(sourceIds(),ids);
    assert.equal(store.batches().length,1);
});

test('Codex reader refreshes stale child dependencies without admitting older uncaptured rows', async t => {
    const { service, sources, project } = await fixture(t);
    const { store } = service;
    const path = join(sources, 'rollout-old.jsonl');
    const rows = [meta('session',project), start('old'), message('u','user','question',2),
        row('response_item',{type:'function_call',call_id:'f',name:'collaboration.followup_task',arguments:'{"target":"worker"}'},3),
        row('event_msg',{type:'item_completed',item:{type:'SubAgentActivity',id:'f',kind:'interacted',agent_thread_id:'worker'}},4),
        row('response_item',{type:'function_call_output',call_id:'f',output:'{}'},5), message('a','assistant','done',6), end('old',7)];
    await writeFile(path,jsonl(rows));
    await service.codex.flush(true);
    const first = store.batches()[0]!;
    const ids = () => store.rows('SELECT sourceId FROM traces ORDER BY id').map(r=>r.sourceId);
    const original = ids();
    assert.equal(original.length,4);
    store.db.exec(`UPDATE agent_capture_periods SET startedAt='2026-01-02T00:00:00.000Z';
        UPDATE codex_sources SET state=json_set(state,'$.version',14),updatedAt='2026-01-03';
        UPDATE codex_execution_sources SET expectedChildren='[{"callId":"f","kind":"followup","agentId":"worker","status":"started"}]';
        UPDATE codex_rounds SET captureStatus='incomplete',gaps='["missing_child:f"]';
        UPDATE batches SET status='blocked'`);
    await writeFile(path,jsonl([...rows,start('unseen',8),message('old-u','user','outside',9),message('old-a','assistant','outside',10),end('unseen',11)]));
    for (let i=0;i<2;i++) await service.codex.flush(true);
    assert.deepEqual(store.rows('SELECT expectedChildren FROM codex_execution_sources').map(r=>r.expectedChildren), ['[]']);
    assert.deepEqual(ids(),original);
    assert.deepEqual(store.batches().map(b=>[b.id,b.status,b.messages]), [[first.id,first.status,first.messages]]);
    await writeFile(path,jsonl(rows).replace('"kind":"interacted"','"kind":"started"'));
    await service.codex.flush(true);
    assert.equal(store.row('SELECT captureStatus FROM codex_rounds')!.captureStatus,'awaiting_children');
    assert.deepEqual(ids(),original);
});

test('Codex legacy delivery follows source order when message clocks run backwards', async t => {
    const { service, sources, project } = await fixture(t);
    const { store, deliveries } = service;
    await writeFile(join(sources,'rollout-order.jsonl'),jsonl([meta('session',project),start('turn'),
        message('u','user','question',2),{...message('a','assistant','first',5),ordinal:3},{...message('b','assistant','second',3),ordinal:4},end('turn',6)]));
    await service.codex.flush(true);
    const batch = store.batches()[0]!;
    assert.deepEqual(batch.messages.map(m=>m.chat_time), [2,5,3].map(n=>row('',{},n).timestamp));
    store.db.exec('UPDATE batches SET messageTraceIds=NULL');
    deliveries.queueLive();
    const sent = store.rows('SELECT b.messages FROM batch_deliveries d JOIN batches b ON b.id=d.batchId');
    assert.deepEqual(sent.map(r=>JSON.parse(String(r.messages)).map((m: any)=>m.chat_time)), [batch.messages.map(m=>m.chat_time)]);
});

test('upgrading reprojects unsent Codex turns and leaves attempted snapshots frozen', async t => {
    const { dir, service, sources, project } = await fixture(t);
    const { store } = service;
    await writeFile(join(sources,'rollout-mapped.jsonl'),jsonl([meta('session',project),
        start('pending'),message('u','user','question',2),message('a','assistant','answer',3),end('pending',4),
        start('attempted',5),message('u2','user','second',6),message('a2','assistant','done',7),end('attempted',8)]));
    await service.codex.flush(true);
    const [pending, attempted] = store.batches().sort((a,b)=>a.createdAt.localeCompare(b.createdAt));
    assert.ok(pending?.messageTraceIds && attempted?.messageTraceIds);
    store.db.prepare('UPDATE batches SET messages=? WHERE id=?').run(JSON.stringify([...pending.messages].reverse()),pending.id);
    store.db.prepare('UPDATE batches SET attempts=1 WHERE id=?').run(attempted.id);
    store.db.exec('PRAGMA user_version=5');
    await service.stop();
    const reopened = new PluginService(join(dir,'data'),{home:dir,codexRoots:[sources]});
    try {
        assert.equal(reopened.store.batchForTurn(attempted.conversationId!)!.messageTraceIds,attempted.messageTraceIds);
        reopened.deliveries.queueLive();
        const sent = reopened.store.row("SELECT b.messages FROM batch_deliveries d JOIN batches b ON b.id=d.batchId WHERE json_extract(b.messages,'$[0].content') IN ('question','answer')");
        assert.deepEqual(JSON.parse(String(sent?.messages)),pending.messages);
    } finally { reopened.close(); }
});

test('a standalone output cannot create a prompt or suppress adjacent turns', async t => {
    const { service, sources, project } = await fixture(t);
    await writeFile(join(sources,'rollout-no-prompt.jsonl'),jsonl([meta('session',project),start('standalone'),
        row('response_item',{type:'function_call_output',name:'build',output:'PRIVATE'},2),
        message('a','assistant','local only',3),end('standalone',4),start('ordinary',5),
        message('u2','user','question',6),message('a2','assistant','answer',7),end('ordinary',8)]));
    await service.codex.flush(true);
    assert.deepEqual(service.store.batches().map(b => b.messages.map(m => m.content)),[['question','answer']]);
    assert.equal(service.store.row("SELECT 1 FROM codex_rounds WHERE rootTurnId='standalone'"), undefined);
    assert.ok(service.store.row("SELECT 1 FROM traces WHERE json_extract(message,'$.content')='local only' AND conversationId IS NULL"));
});

test('an older child cannot satisfy a confirmed follow-up during either live or historical capture', async t => {
    const { service, sources, project } = await fixture(t);
    const parent = join(sources,'rollout-parent.jsonl'), child = join(sources,'rollout-child.jsonl');
    const childTurn = (id: string, at: number) => [start(id,at,1,{root_turn_id:'root',parent_turn_id:'root'}),
        message(id+'-u','user','task',at+1),message(id+'-a','assistant','result',at+2),end(id,at+3)];
    await writeFile(child,jsonl([meta('worker',project,1,{parent_thread_id:'parent',agent_path:'/root/w'}),...childTurn('old',3)]));
    await writeFile(parent,jsonl([meta('parent',project),start('root'),message('u','user','delegate',2),
        row('response_item',{type:'function_call',namespace:'multi_agent_v1',name:'followup_task',call_id:'c',arguments:'{"target":"worker"}'},7),
        row('event_msg',{type:'item_completed',item:{type:'CollabAgentToolCall',tool:'followup_task',id:'c',status:'completed',receiver_thread_ids:['worker']}},8),
        row('event_msg',{type:'item_completed',item:{type:'SubAgentActivity',id:'c',kind:'started',agent_thread_id:'worker',agent_path:'/root/w'}},9),
        row('response_item',{type:'function_call_output',call_id:'c',output:'ok'},10),
        message('a','assistant','done',16),end('root',17)]));
    const scope = service.store.memory.all().find(s => s.agentType === 'codex-cli')!;
    const select = async () => (await service.history.selectTurns(scope.id,row('',{},0).timestamp,row('',{},20).timestamp,5)).turns;
    await service.codex.flush(true);
    assert.equal(service.store.batches().length,0);
    assert.deepEqual(await select(),[]);
    await appendFile(child,jsonl(childTurn('fresh',11)));
    await service.codex.flush(true);
    assert.equal(service.store.batches().length,1);
    assert.deepEqual((await select()).map(t => t.turnKey),['root']);
});

test('Codex retires an old guardian source without admitting approval bodies or blocking the parent', async t => {
    const { service, sources, project } = await fixture(t);
    const child = join(sources,'rollout-review.jsonl');
    const review = (source: object) => jsonl([meta('review',project,1,{parent_thread_id:'parent',source}),
        start('check',3,1,{root_turn_id:'root',turn_attribution:{turn_trigger:'guardian_review'}}),
        row('response_item',{type:'agent_message',content:[{type:'input_text',text:'PRIVATE'}],internal_chat_message_metadata_passthrough:{turn_id:'root'}},4),
        message('risk','assistant','PRIVATE review',5),end('check',6)]);
    await writeFile(join(sources,'rollout-parent.jsonl'),jsonl([meta('parent',project),start('root'),
        message('u','user','request',2),message('a','assistant','final',7),end('root',8)]));
    await writeFile(child,review({subagent:{thread_spawn:{parent_thread_id:'parent'}}}));
    await service.codex.flush(true);
    assert.equal(service.store.row('SELECT captureStatus FROM codex_rounds')?.captureStatus,'awaiting_children');
    service.store.db.prepare("UPDATE codex_sources SET state=json_set(state,'$.version',13),updatedAt='2026-01-02' WHERE path=?").run(child);
    await writeFile(child,review({subagent:{other:'guardian'}}));
    await service.codex.flush(true);
    await service.codex.flush(true);
    assert.equal(service.store.row('SELECT captureStatus FROM codex_rounds')?.captureStatus,'complete');
    assert.equal(service.store.row("SELECT 1 FROM codex_execution_map WHERE nativeSessionId='review'"),undefined);
    assert.deepEqual(service.store.batches().map(b=>b.messages.map(m=>m.content)),[['request','final']]);
    const scope = service.store.memory.all().find(s => s.agentType === 'codex-cli')!;
    const selected = await service.history.selectTurns(scope.id,row('',{},0).timestamp,row('',{},10).timestamp,5);
    assert.deepEqual(selected.turns.map(t=>[t.sessionId,t.turnKey]),[['parent','root']]);
});

test('a confirmed follow-up uses the native millisecond start within the reported second', async t => {
    const { service, sources, project } = await fixture(t);
    const dispatch = row('event_msg',{type:'item_completed',item:{type:'SubAgentActivity',id:'c',kind:'started',agent_thread_id:'worker'}},5);
    dispatch.timestamp = dispatch.timestamp.replace('.000','.500');
    await writeFile(join(sources,'rollout-parent.jsonl'),jsonl([meta('parent',project),start('root'),message('u','user','delegate',2),
        row('response_item',{type:'function_call',name:'collaboration.followup_task',call_id:'c',arguments:'{"target":"worker"}'},4),
        dispatch,row('response_item',{type:'function_call_output',call_id:'c',output:'ok'},6),
        message('a','assistant','done',14),end('root',15)]));
    const path=join(sources,'rollout-worker.jsonl');
    const child = (id:string, ms:string, ordinal:number) => {
        const begin = start(id,5,1,{root_turn_id:'root',parent_turn_id:'root',started_at:Date.parse(row('',{},5).timestamp)/1000});
        begin.timestamp = begin.timestamp.replace('.000','.'+ms);
        return [begin,message(id,'assistant','child '+id,ordinal),end(id,ordinal+1)];
    };
    await writeFile(path,jsonl([meta('worker',project,1,{parent_thread_id:'parent'}),...child('old','300',7)]));
    await service.codex.flush(true);
    assert.equal(service.store.batches().length,0);
    await appendFile(path,jsonl(child('fresh','600',10)));
    await service.codex.flush(true);
    assert.equal(service.store.batches().length,1);
    const scope = service.store.memory.all().find(s=>s.agentType==='codex-cli')!;
    const selected = await service.history.selectTurns(scope.id,row('',{},0).timestamp,row('',{},16).timestamp,5);
    assert.deepEqual(selected.turns.map(t=>[t.sessionId,t.turnKey]),[['parent','root']]);
});

test('Codex never adopts a foreign child by root ID when its explicit parent is unavailable', async t => {
    const { service, project } = await fixture(t);
    const owner = parseCodexRollout(jsonl([meta('parent',project), start('root'), message('u','user','question',2),
        message('a','assistant','answer',8),end('root',9)]),'owner');
    const child = (id:string,parent:string) => parseCodexRollout(jsonl([meta(id,'/worktree',1,{parent_thread_id:parent}),
        start(id+'-turn',3,1,{root_turn_id:'root'}), message('result','assistant',id,4),end(id+'-turn',5)]),id);
    const sources = [owner,child('worker','parent'),child('grandchild','worker'),child('foreign','unavailable'),child('cycle','cycle')];
    for(let i=0;i<2;i++) service.store.applyCodexSnapshots(sources,{requireBinding:true,prepareUploads:true});
    assert.deepEqual(service.store.rows('SELECT nativeSessionId FROM codex_execution_map ORDER BY 1').map(r=>r.nativeSessionId),['grandchild','parent','worker']);
    const [batch] = service.store.batches();
    assert.deepEqual(service.store.batches().map(b=>b.spaceIds),[['space']]);
    assert.deepEqual(batch!.messages.map(m=>m.content),['question','grandchild','worker','answer']);
    assert.equal(new Set(batch!.messages.map(m=>m.id)).size,4);
});

test('an accepted pre-upgrade collaboration body covers the new summary on history replay', async t => {
    const { service, sources, project } = await fixture(t);
    const { store, deliveries } = service;
    const scope = store.memory.all().find(s=>s.agentType==='codex-cli')!;
    const cutoff = row('',{},12).timestamp;
    store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run(cutoff,scope.id);
    const args = JSON.stringify({target:'worker',message:'PRIVATE task'});
    const output = JSON.stringify({agents_states:{worker:{completed:'PRIVATE result'}}});
    await writeFile(join(sources,'rollout-parent.jsonl'),jsonl([meta('parent',project),start('root'),message('u','user','request',2),
        row('response_item',{type:'function_call',name:'collaboration.send_input',call_id:'c',arguments:args},3),
        row('response_item',{type:'function_call_output',call_id:'c',output},4),
        message('a','assistant','done',5),end('root',6)]));
    const selected = await service.history.selectTurns(scope.id,row('',{},0).timestamp,cutoff,5);
    const history = await service.history.materializeSelected(scope.id,selected.turns,cutoff);
    const queue = () => [...deliveries.sessionHistoryBatches(scope.id,'space','parent',history.records)].filter(id=>typeof id==='string');
    const [id] = queue();
    assert.ok(id);
    const batch = store.batch(id)!;
    assert.equal(batch.messages.length,4);
    assert.doesNotMatch(JSON.stringify(deliveries.request(batch.sessionId,'space',batch.messages)),/PRIVATE/);
    const old = structuredClone(batch.messages);
    old[1]!.tool_calls = [{id:'c',type:'function',function:{name:'collaboration.send_input',arguments:args}}];
    old[2]!.content = output;
    store.db.prepare('UPDATE batches SET messages=? WHERE id=?').run(JSON.stringify(old),id);
    deliveries.update(store.row('SELECT * FROM batch_deliveries WHERE batchId=?',id)!,{status:'accepted',attempts:1,taskId:'legacy'});
    assert.deepEqual(queue(),[]);
    assert.deepEqual(store.batch(id)!.messages,old);
});

test('conflicting session metadata never admits a valid-looking tool pair', async t => {
    const { service, sources, project } = await fixture(t);
    await writeFile(join(sources,'rollout-conflict.jsonl'),jsonl([meta('session',project), start('t'),
        message('u','user','question',2),meta('foreign','/another/project'),
        row('response_item',{type:'function_call',name:'read',call_id:'c',arguments:'{}'},3),
        row('response_item',{type:'function_call_output',call_id:'c',output:'PRIVATE'},4),
        message('a','assistant','done',5),end('t',6)]));
    await service.codex.flush(true);
    assert.equal(service.store.batches().length,0);
    assert.match(String(service.store.row('SELECT gaps FROM codex_source_meta')?.gaps),/session_identity_conflict/);
});

const toolTurn = (project: string) => [
    meta('session', project), start('old'), message('u', 'user', 'calculate', 2),
    row('response_item', {type:'custom_tool_call', name:'exec', input:'1+1', call_id:'calc'}, 3),
    row('response_item', {type:'custom_tool_call_output', call_id:'calc', output:'2'}, 4),
    message('a', 'assistant', 'two', 5), end('old', 6),
];

test('reinstall preserves native tool evidence when a later turn revalidates the checkpoint', async t => {
    const {service, sources, project} = await fixture(t);
    const {store, codex} = service;
    const path = join(sources, 'rollout-reinstall.jsonl');
    await writeFile(path, jsonl(toolTurn(project)));
    await codex.flush(true);
    const original = store.rows('SELECT id,sourceId,raw,message FROM traces ORDER BY id');
    store.db.exec("UPDATE agent_capture_periods SET startedAt='2026-01-02T00:00:00.000Z'; UPDATE codex_sources SET updatedAt='2026-01-01'");
    await codex.flush(true);
    await appendFile(path, jsonl([start('next',1,2),message('next-u','user','again',2,2)]));
    await codex.flush(true);
    assert.equal(store.row("SELECT gaps FROM codex_rounds WHERE rootTurnId='old'")?.gaps, '[]');
    assert.deepEqual(store.rows('SELECT id,sourceId,raw,message FROM traces ORDER BY id LIMIT 4'), original);
});

for (const scenario of ['intact','changed','missing','missing-turn','unbatched','attempted','local-only'] as const) {
    test('recover a compacted Codex checkpoint across a capture boundary: ' + scenario, async t => {
        const {service, sources, project} = await fixture(t);
        const {store, codex} = service;
        const path = join(sources, 'rollout-repair.jsonl');
        const rows = toolTurn(project);
        await writeFile(path, jsonl(rows));
        await codex.flush(true);
        const batch = store.batches()[0]!;
        const traces = () => store.rows('SELECT id,sourceId,raw,message FROM traces WHERE conversationId=? ORDER BY id', batch.conversationId!);
        const original = traces();
        const state = store.codex.restoreCheckpoint(path,String(store.row('SELECT state FROM codex_sources')!.state))!;
        const turn = state.parser.snapshot.turns[0];
        const gaps = ['binding_boundary','unresolved_tool_pair:3','unresolved_tool_pair:4'];
        turn.gaps = gaps;
        for (const [index,record] of turn.records.entries())
            record.raw = {...JSON.parse(String(original[index]!.raw)), message:record.message};
        store.db.prepare("UPDATE codex_sources SET state=?,updatedAt='2026-01-03'").run(JSON.stringify(state));
        store.db.exec(`UPDATE agent_capture_periods SET startedAt='2026-01-02T00:00:00.000Z';
            UPDATE codex_execution_sources SET gaps='${JSON.stringify(gaps)}';
            UPDATE codex_rounds SET captureStatus='incomplete',gaps='${JSON.stringify(gaps)}';
            UPDATE turns SET completedAt=NULL;
            UPDATE batches SET status='blocked',error='Codex 整轮轨迹尚未收齐'`);
        if (scenario === 'unbatched') store.db.exec('UPDATE traces SET batchId=NULL; DELETE FROM batches');
        if (scenario === 'attempted') store.db.exec("UPDATE batches SET attempts=1,status='accepted',uploaded=1");
        if (scenario === 'local-only') store.db.exec("UPDATE batches SET status='local_only',error=NULL");
        const frozen = store.rows('SELECT * FROM batches');
        if (scenario === 'changed') await writeFile(path,jsonl(rows).replace('"output":"2"','"output":"3"'));
        if (scenario === 'missing') await writeFile(path,jsonl(rows.filter(r=>r.ordinal!==4)));
        if (scenario === 'missing-turn') await writeFile(path,jsonl([rows[0],start('unrelated',7,2),message('other','user','new prompt',8,2)]));
        await codex.flush(true);
        const complete = scenario !== 'changed' && !scenario.startsWith('missing');
        assert.equal(store.row("SELECT captureStatus FROM codex_rounds WHERE rootTurnId='old'")?.captureStatus,complete ? 'complete' : 'incomplete');
        assert.equal(!!store.row('SELECT completedAt FROM turns WHERE id=?',batch.conversationId!)?.completedAt,complete);
        assert.deepEqual(traces(),original);
        assert.equal(store.viewerSessionDetail(batch.sessionId,1,10).groups[0]?.traces.length,4);
        if (scenario === 'unbatched') store.preparePendingUploads();
        if (scenario === 'intact') assert.deepEqual(store.batches().map(b=>[b.id,b.status,b.messages]),[[batch.id,batch.status,batch.messages]]);
        else assert.deepEqual(store.rows('SELECT * FROM batches'),frozen);
        assert.equal(await codex.flush(true),false);
        if (!complete) {
            await writeFile(path, jsonl(rows));
            await codex.flush(true);
            assert.equal(store.row("SELECT captureStatus FROM codex_rounds WHERE rootTurnId='old'")?.captureStatus, 'complete');
            assert.deepEqual(traces(),original);
        }
    });
}
