import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, realpath, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { profiles } from '../../src/adapters/registry.ts';
import { normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { parseCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';
import { readDoubaoTurn, doubaoSessionsPath } from '../../src/adapters/doubao-work/capture.ts';
import { readPrimeSession } from '../../src/adapters/prime-agent/sessions.ts';
import { captureEvent, readTranscript } from '../../src/adapters/_shared/transcript.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { captureRecords } from '../../src/adapters/opencode-v1/extension/capture.ts';
import { parseTurn } from '../../src/adapters/cursor-cli/turn-transcript.ts';
import { HistoryService } from '../../src/server/history.ts';
import { Store } from '../helpers/configured-service.ts';

test('a callback receipt admits a live message without inventing a source clock', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const message = {role:'user',content:'fixture'};
    const receipt = captureEvent({});
    const record = normalizeTaskTrace('cline-cli', {sourceId:'u',raw:receipt,message})!;
    assert.equal(record.message?.chat_time,undefined);
    assert.ok(store.memory.recordTime(record.raw));
    const timestamp = '2026-01-04T03:02:01.000Z';
    const native = normalizeTaskTrace('cline-cli', {sourceId:'v',raw:captureEvent({createdAt:timestamp}),message})!;
    assert.equal(native.message?.chat_time,timestamp);
    const wrapper = normalizeTaskTrace('cline-cli',{sourceId:'w',raw:captureEvent({chat_time:timestamp}),message})!;
    assert.equal(wrapper.message?.chat_time,timestamp);
    assert.notEqual(store.memory.recordTime(wrapper.raw),timestamp);
});

test('OpenCode keeps the native clock distinct from callback receipt across projection', () => {
    const project = (info: Record<string,unknown>) => normalizeTaskTrace('opencode-v1',
        captureRecords(captureEvent({id:'u',role:'user',...info}),'fixture','turn')[0]!)!;
    assert.equal(project({}).message?.chat_time,undefined);
    const separateTools = captureRecords(captureEvent({id:'a',role:'assistant',timestamp:'2026-01-01'}),
        [{type:'tool',callID:'call',tool:'Read',state:{status:'completed',input:{},output:'result'}}],'turn');
    assert.deepEqual(separateTools.map(record => record.message?.chat_time),[undefined,undefined]);
    assert.equal(project({time:{created:1760000000000}}).message?.chat_time,new Date(1760000000000).toISOString());
});

test('Cursor uses the generation receipt for admission and the per-message clock for chat time', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const submittedAt = '2026-01-04T03:00:00.000Z', messageTime = '2026-01-04T03:01:00.000Z';
    const source = [
        {role:'user',content:'prompt'},
        {role:'assistant',content:'a'},
        {role:'assistant',content:'b',timestamp:messageTime},
        {type:'turn_ended'}
    ];
    const turn = parseTurn(Buffer.from(source.map(row => JSON.stringify(row)).join('\n')+'\n'),0,
        {nativeSessionId:'s',nativeTurnId:'t',submittedAt}, {role:'user',content:'prompt'},false);
    assert.equal(turn.kind,'parsed');
    if (turn.kind !== 'parsed') return;
    const records = turn.records.map(row => normalizeTaskTrace('cursor-cli',row)!);
    assert.deepEqual(records.map(row => row.message?.chat_time),[undefined,messageTime]);
    assert.ok(records.every(row => store.memory.recordTime(row.raw) === submittedAt));
});

test('Cursor split tool calls inherit their native message clock without a wrapper timestamp', () => {
    const time = '2026-01-04T03:02:01.000Z';
    const rows = [{role:'user',content:'prompt'}, {message:{role:'assistant',content:'answer',chat_time:time,
        tool_calls:[{id:'call',type:'function',function:{name:'Read',arguments:'{}'}}]}}, {type:'turn_ended'}];
    const turn = parseTurn(Buffer.from(rows.map(row=>JSON.stringify(row)).join('\n')+'\n'),0,
        {nativeSessionId:'s',nativeTurnId:'t',submittedAt:new Date().toISOString()},{role:'user',content:'prompt'},false);
    assert.equal(turn.kind,'parsed');
    if (turn.kind==='parsed') assert.deepEqual(turn.records.map(row=>row.message?.chat_time),[time,time]);
});

test('a native message time remains verifiable when its stored turn is selected for history', async t => {
    const store = new Store(':memory:'), history = new HistoryService(store);
    t.after(() => { history.close(); store.close(); });
    const {scopeId} = store.bindProject('P','/project','S','http://fixture','qwen-code');
    const session = store.registerSession({agentType:'qwen-code',nativeSessionId:'live',cwd:'/project'});
    const sourceTime = new Date(Date.now()+1000).toISOString();
    store.startTurn(session.id,'turn');
    store.capture(session.id,[{sourceId:'u',raw:captureEvent({createdAt:sourceTime}),message:{role:'user',content:'fixture'}}]);
    store.finalizeTurn(session.id,'turn',sourceTime);
    const selected = await history.selectTurns(scopeId,sourceTime,sourceTime,1);
    assert.equal(selected.skipped,0);
    assert.deepEqual(selected.turns.map(turn => turn.turnKey),['turn']);
    const imported = await history.materializeSelected(scopeId,selected.turns,sourceTime);
    assert.equal(imported.records.length,1);
    assert.deepEqual(store.rows("SELECT json_extract(message,'$.chat_time') AS time FROM traces WHERE sourceId=?",'u').map(row => row.time),[sourceTime]);
});

test('all 24 registered adapters preserve the host clock through capture and queue projection', async t => {
    const home = await realpath(await mkdtemp(join(tmpdir(), 'pm-clocks-')));
    const store = new Store(':memory:');
    t.after(async () => { store.close(); await rm(home, {recursive:true,force:true}); });
    const timestamp = '2024-05-01T13:14:15.000Z';
    const message = {role:'assistant',content:'answer'};
    const path = join(home,'session.jsonl');
    const lines = (rows: unknown[]) => rows.map(row=>JSON.stringify(row)).join('\n')+'\n';
    const user = {id:'u',type:'message',uuid:'u',sessionId:'session',promptId:'turn',timestamp,message:{role:'user',content:'question'}};
    await writeFile(path,lines([user,{id:'a',type:'message',sessionId:'session',parentId:'u',timestamp,message}]));
    const prime = join(home,'prime.jsonl');
    await writeFile(prime,lines([{type:'session',id:'prime',cwd:home},user,{id:'a',type:'message',parentId:'u',timestamp,message}]));
    const system = join(doubaoSessionsPath(home),'100','agents','main','system');
    await mkdir(system,{recursive:true});
    await writeFile(join(system,'assignment.md'),'# Assignment\n- Role: main\n## ['+timestamp+'] 需求\nquestion\n');
    await writeFile(join(system,'trajectory.jsonl'),lines([{...message,createdAt:timestamp}]));

    assert.equal(profiles.length,24);
    for (const {id,agentId} of profiles) await t.test(id,async () => {
        let record;
        if (id === 'doubao-work') {
            const turn = await readDoubaoTurn({sessionId:'100',questionId:'110',answerId:'120',root:home,startedAt:Date.parse(timestamp)},home);
            record = turn?.at(-1);
        } else if (id === 'prime-agent') {
            record = (await readPrimeSession(prime)).turns[0]?.records.at(-1);
        } else if (id === 'codex-cli') {
            const rows = [{type:'session_meta',payload:{id:'session',cwd:home,source:'cli'}},
                {type:'event_msg',payload:{type:'task_started',turn_id:'turn'}},
                {type:'response_item',payload:{type:'message',role:'assistant',content:[{type:'output_text',text:'answer'}]}},
                {type:'event_msg',payload:{type:'task_complete',turn_id:'turn'}}];
            record = parseCodexRollout(lines(rows.map(row=>({...row,timestamp})))).turns[0]?.records.at(-1);
        } else if (id === 'cursor-cli') {
            const turn = parseTurn(Buffer.from(lines([{role:'user',content:'question'},{...message,createdAt:timestamp},{type:'turn_ended'}])),
                0,{nativeSessionId:'s',nativeTurnId:'t',submittedAt:new Date().toISOString()},user.message,false);
            if (turn.kind === 'parsed') record = turn.records.at(-1);
        } else if (id === 'copilot-cli') {
            record = (await normalizeHook(id,{sessionId:'session',cwd:home,timestamp:Date.parse(timestamp),prompt:'question'},
                {event:'userPromptTransformed'})).records?.[0];
        } else if (['opencode-v1','opencode-v2','kilo-cli'].includes(id)) {
            record = captureRecords(captureEvent({id:'a',role:'assistant',time:{created:Date.parse(timestamp)}}),'answer','t')[0];
        } else if (id === 'deepseek-harness') {
            record = {sourceId:'a',raw:captureEvent({type:'assistant/message',data:{message:{...message,createdAt:timestamp}}})};
        } else if (id === 'cline-cli') {
            record = {sourceId:'a',raw:captureEvent({assistantMessage:message}),message:{...message,timestamp}};
        } else if (id === 'claude-code' || id === 'pi') {
            record = (await readTranscript(path)).at(-1);
        } else {
            // These profiles enter through the transcript-bearing Hook shared by their installers.
            const event = await normalizeHook(id,{session_id:'session',sessionId:'session',cwd:home,transcript_path:path},
                {event:'Stop',env:{HOME:home}});
            record = event.records?.find(item=>item.message?.role==='assistant');
        }
        assert.ok(record,id);
        const normalized = normalizeTaskTrace(agentId,record);
        assert.equal(normalized?.message?.chat_time,timestamp,id);
        assert.ok(normalized);
        const {scopeId} = store.bindProject(id,home,'space','http://fixture',agentId);
        store.db.prepare('UPDATE capture_windows SET startedAt=? WHERE scopeId=?').run(timestamp,scopeId);
        const session = store.registerSession({agentType:agentId,nativeSessionId:id,cwd:home});
        store.startTurn(session.id,'turn');
        store.capture(session.id,[{...normalized,nativeTurnId:'turn'}]);
        store.finalizeTurn(session.id,'turn');
        const trace = store.row('SELECT createdAt,message FROM traces WHERE sessionId=?',session.id)!;
        assert.ok(typeof trace.createdAt === 'string' && trace.createdAt > timestamp);
        assert.equal(JSON.parse(String(trace.message)).chat_time,timestamp);
        assert.equal(store.batches().find(batch=>batch.sessionId===session.id)?.messages[0]?.chat_time,timestamp);
    });
});
