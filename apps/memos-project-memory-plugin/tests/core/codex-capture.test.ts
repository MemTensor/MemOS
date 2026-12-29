import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rename, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { PluginService } from '../helpers/configured-service.ts';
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
    service.store.db.exec("UPDATE agent_capture_periods SET startedAt='2025-01-01T00:00:00.000Z'; UPDATE capture_windows SET startedAt='2025-01-01T00:00:00.000Z'");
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
    await service.captureCodex(true);
    const sessions=service.store.state().sessions;
    assert.equal(sessions.length,1);
    assert.equal(sessions[0]!.nativeSessionId,'parent');
    const detail=service.store.sessionDetail(String(sessions[0]!.id),1,10,'turn');
    assert.equal(detail.total,1);
    assert.equal(detail.groups![0]!.traces.length,6);
    assert.equal(service.store.batches().length,1);
    assert.deepEqual(service.store.batches()[0]!.messages.map(message => message.chat_time),
        [2, 3, 4, 5, 6, 8].map(ordinal => row('', {}, ordinal).timestamp));
    const archive = join(sources, 'archived_sessions');
    await mkdir(archive);
    await rename(parent, join(archive, 'rollout-parent.jsonl'));
    await rename(child, join(archive, 'rollout-child.jsonl'));
    await service.captureCodex(true);
    assert.equal(service.store.rows('SELECT captureStatus FROM codex_rounds')[0]!.captureStatus, 'complete', JSON.stringify(service.store.rows('SELECT * FROM codex_rounds')));
    assert.equal(service.store.sessionDetail(String(sessions[0]!.id),1,10,'turn').groups![0]!.traces.length,6);
    assert.equal(service.store.rows('SELECT * FROM codex_sources WHERE path IN (?,?)',parent,child).length,0);
    await service.captureCodex(true);
    assert.equal(service.store.rows('SELECT * FROM codex_sources WHERE path IN (?,?)',parent,child).length,0, 'retired readers stay retired on later polling');
});

const turnRows = (project: string) => [
    meta('session', project), start('turn'), message('user', 'user', 'question', 2),
    message('answer', 'assistant', 'answer', 3), end('turn', 4),
];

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

test('Codex response accounting never enters messages or blocks a complete turn', async t => {
    const { service, sources, project } = await fixture(t);
    const usage = (n: number) => row('event_msg', { type: 'raw_response_completed',
        response_id: 'accounting-only', token_usage: { total_tokens: 123 }, usage_metadata: {} }, n);
    await writeFile(join(sources,'rollout-accounting.jsonl'),jsonl([
        meta('session',project),start('turn'),message('u','user','question',2),usage(3),
        message('a','assistant','answer',4),usage(5),end('turn',6),
        start('other',7),message('u2','user','second',8),row('event_msg',{type:'unknown_payload'},9),
        message('a2','assistant','second answer',10),end('other',11),
    ]));
    await service.codex.flush(true);
    assert.equal(service.store.row("SELECT captureStatus FROM codex_rounds WHERE rootTurnId='turn'")?.captureStatus,'complete');
    assert.match(String(service.store.row("SELECT gaps FROM codex_rounds WHERE rootTurnId='other'")?.gaps),/unknown_event:event_msg:unknown_payload/);
    const batches = service.store.batches();
    assert.deepEqual(batches.map(batch => batch.messages.map(m => m.content)),[['question','answer']]);
    assert.doesNotMatch(JSON.stringify(batches),/raw_response_completed|accounting-only|token_usage|usage_metadata/);
});

test('unrecognized accounting metadata is nonblocking but unknown task content stays local', async t => {
    const { service, sources, project } = await fixture(t);
    await writeFile(join(sources,'rollout-events.jsonl'),jsonl([
        meta('session',project),start('valid'),message('u','user','question',2),
        row('event_msg',{type:'new_usage_event',metrics:{token_count:123},duration_ms:5},3),
        message('a','assistant','answer',4),end('valid',5),
        start('uncertain',6),message('u2','user','second',7),
        row('event_msg',{type:'new_usage_event',metrics:{token_count:2},content:'unknown task payload'},8),
        message('a2','assistant','second answer',9),end('uncertain',10),
    ]));
    await service.codex.flush(true);
    assert.deepEqual(service.store.batches().map(b=>b.messages.map(m=>m.content)),[['question','answer']]);
    assert.match(String(service.store.row("SELECT gaps FROM codex_rounds WHERE rootTurnId='uncertain'")?.gaps),/unknown_event/);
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
