import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { Store } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { DatabaseSync } from 'node:sqlite';
import { HistoryService } from '../../src/server/history.ts';
import { parseCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';

test('select the newest complete turns globally, then group by original session and source order; reread only frozen turns', async t => {
    const home = await mkdtemp(join(tmpdir(), 'pm-history-select-')), root = '/project';
    const directory = join(home, '.pi/agent/sessions', 'project');
    await mkdir(directory, {recursive:true});
    const store = new Store(':memory:'), history = new HistoryService(store, {home});
    t.after(async () => { history.close(); store.close(); await rm(home,{recursive:true,force:true}); });
    const {scopeId} = store.bindProject('P',root,'space','http://fixture','pi');
    const day = '2026-12-01T';
    const make = (id: string, turns: [string,string,string][]) => [
        {id, type:'session', cwd:root, timestamp:day+(id === 'A'?'06':'07')+':00:00Z'},
        ...turns.flatMap(([key,start,end])=>[
            {type:'message',id:key, timestamp:day+start+'Z', message:{role:'user',content:key}},
            {type:'message',id:key+'-answer', timestamp:day+end+'Z', message:{role:'assistant',content:key,stopReason:'stop'}}]),
    ].map(row=>JSON.stringify(row)).join('\n');
    const turnsA: [string,string,string][] = [['old','00:01:00','00:02:00'], ['one','09:00:00','12:00:00'], ['two','10:50:00','10:51:00']];
    const file = join(directory,'A.jsonl');
    await writeFile(file,make('A',turnsA));
    await writeFile(join(directory,'B.jsonl'),make('B',[['three','10:00:00','10:20:00']]));
    const cutoff=day+'15:00:00.000Z';
    const selected=await history.selectTurns(scopeId,day+'00:00:00.000Z',cutoff,3);
    assert.deepEqual(selected.turns.map(turn=>[turn.sessionId,turn.turnKey]),[['A','one'],['A','two'],['B','three']]);
    assert.equal(selected.skipped,0);
    assert.equal(store.row('SELECT COUNT(*) n FROM traces')!.n,0);
    await writeFile(file,make('A',[...turnsA,['late','13:00:00','13:30:00']]));
    const restarted=new HistoryService(store,{home});
    const collectedAt = '2027-01-15T08:00:00.000Z';
    t.mock.timers.enable({apis:['Date'], now: Date.parse(collectedAt)});
    const batch=await restarted.materializeSelected(scopeId,JSON.parse(JSON.stringify(selected.turns.slice(0,2))),cutoff);
    assert.deepEqual(batch.records.map(r=>r.sourceId),['entry:one','entry:one-answer','entry:two','entry:two-answer']);
    assert.ok(batch.records.every(record => Object.keys(record).length === 2));
    const clocks = () => store.rows("SELECT createdAt, json_extract(message,'$.chat_time') AS chat_time FROM traces ORDER BY id")
        .map(row => [row.createdAt,row.chat_time]);
    const expectedClocks = ['09:00','12:00','10:50','10:51'].map(time => [collectedAt, day+time+':00.000Z']);
    assert.deepEqual(clocks(),expectedClocks);
    t.mock.timers.tick(60_000);
    await restarted.materializeSelected(scopeId,selected.turns.slice(0,2),cutoff);
    assert.deepEqual(clocks(),expectedClocks);
    store.db.prepare("UPDATE traces SET message=json_set(message,'$.chat_time',?) WHERE sourceId='entry:one'").run(cutoff);
    const conflict = await restarted.materializeSelected(scopeId,selected.turns.slice(0,2),cutoff);
    assert.equal(conflict.skipped,1);
    assert.deepEqual(conflict.records.map(record=>record.sourceId),['entry:two','entry:two-answer']);
    const changed=make('A',turnsA).replace('"content":"one"', '"content":"rewritten"');
    await writeFile(file,changed);
    assert.equal((await restarted.materializeSelected(scopeId,selected.turns.slice(0,2),cutoff)).skipped,1);
    restarted.close();
});

test('local-only turns use stored message.chat_time and skip an entire turn with missing time', async t => {
    const store = new Store(':memory:'), history = new HistoryService(store);
    t.after(() => { history.close(); store.close(); });
    const {scopeId} = store.bindProject('P','/project','S','http://fixture','cursor-cli');
    const session = store.registerSession({agentType:'cursor-cli',nativeSessionId:'local',cwd:'/project'});
    const start='2026-12-01T01:00:00.000Z', end='2026-12-01T01:01:00.000Z', cutoff='2026-12-02T00:00:00.000Z';
    for (const [key,complete] of [['good',true],['missing',true],['receipt',true],['open',false]] as const) {
        const turn = store.startTurn(session.id,key,false);
        for (const [role,time] of [['user',start],['assistant',end]]) {
            const timed = key!=='receipt' && !(key==='missing' && role==='assistant');
            store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
                .run(session.id,turn.id,key+role,JSON.stringify({createdAt:cutoff}),JSON.stringify({role,content:key,...(timed?{chat_time:time}:{})}),cutoff);
        }
        if (complete) store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(end,turn.id);
    }
    const selected = await history.selectTurns(scopeId,start,cutoff,1000);
    assert.deepEqual(selected.turns.map(turn=>turn.turnKey),['good']);
    assert.equal(selected.skipped,2);
    const {records} = await history.materializeSelected(scopeId,selected.turns,cutoff);
    assert.deepEqual(records.map(record=>record.sourceId),['gooduser','goodassistant']);
    store.db.prepare("UPDATE traces SET message=? WHERE sourceId='gooduser'").run(JSON.stringify({role:'user',content:'changed'}));
    assert.deepEqual(await history.materializeSelected(scopeId,selected.turns,cutoff),{records:[],skipped:1});
});

test('Codex subagent messages stay in the selected owner turn and preserve their original sender and time', async t => {
    const home = await mkdtemp(join(tmpdir(),'pm-auto-history-codex-')), root='/project';
    const store = new Store(':memory:'), history = new HistoryService(store,{codexRoots:[home]});
    t.after(async()=>{history.close();store.close();await rm(home,{recursive:true,force:true});});
    const {scopeId} = store.bindProject('P',root,'space','http://fixture','codex-cli');
    const stamp=(n:number)=>'2026-12-01T00:00:'+String(n).padStart(2,'0')+'.000Z';
    const row=(type:string,payload:object,n:number)=>JSON.stringify({type,payload,ordinal:n,timestamp:stamp(n)})+'\n';
    const msg=(role:string,text:string,n:number)=>row('response_item',{type:'message',id:text,role,content:text},n);
    const task=(type:string,turn_id:string,n:number,extra={})=>row('event_msg',{type,turn_id,...extra},n);
    await writeFile(join(home,'rollout-parent.jsonl'),row('session_meta',{id:'parent',cwd:root,source:'cli'},0)
        +task('task_started','R',1)+msg('user','delegate',2)
        +row('response_item',{type:'function_call',id:'spawn',call_id:'spawn',name:'collaboration.spawn_agent',arguments:'{"task_name":"worker"}'},3)
        +row('response_item',{type:'function_call_output',id:'result',call_id:'spawn',output:'{"agent_id":"child","task_name":"/root/worker"}'},4)
        +msg('assistant','done',8)+task('task_complete','R',9));
    await writeFile(join(home,'rollout-child.jsonl'),row('session_meta',{id:'child',cwd:'/worktree',source:{subagent:{thread_spawn:{parent_thread_id:'parent'}}},
        parent_thread_id:'parent',agent_path:'/root/worker',subagent_history_start_ordinal:1},0)
        +task('task_started','C',1,{root_turn_id:'R',turn_attribution:{parent_turn_id:'R',root_turn_id:'R'}})
        +msg('user','task',5)+msg('assistant','result',6)+task('task_complete','C',7));
    const live = parseCodexRollout(row('session_meta',{id:'parent',cwd:root,source:'cli'},10)
        +task('task_started','live',11)+msg('user','current',12),'live-source');
    store.applyCodexSnapshots([live],{prepareUploads:false,requireBinding:true});
    const liveTurn = store.row("SELECT id FROM turns WHERE nativeKey='live'")!.id;
    store.db.exec(`CREATE TRIGGER protect_live BEFORE UPDATE ON traces
        WHEN OLD.conversationId=(SELECT id FROM turns WHERE nativeKey='live') BEGIN SELECT RAISE(ABORT,'历史任务重写实时轨迹'); END;`);
    const selected=await history.selectTurns(scopeId,stamp(0),stamp(10),1);
    assert.deepEqual(selected.turns.map(item=>[item.sessionId,item.turnKey]),[['parent','R']]);
    const result=await history.materializeSelected(scopeId,selected.turns,stamp(10));
    assert.equal(result.skipped,0);
    assert.equal(store.row("SELECT currentTurnId FROM sessions WHERE nativeSessionId='parent'")?.currentTurnId,liveTurn);
    assert.equal(store.row("SELECT captureStatus FROM codex_rounds WHERE rootTurnId='live'")?.captureStatus,'collecting');
    assert.deepEqual(result.records.map(record=>[record.nativeSessionId,store.row("SELECT json_extract(message,'$.chat_time') AS time FROM traces WHERE sourceId=?",record.sourceId)?.time]),[
        ['parent',stamp(2)],['parent',stamp(3)],['parent',stamp(4)],['child',stamp(5)],['child',stamp(6)],['parent',stamp(8)]]);
    assert.ok(result.records.every(record => store.row('SELECT isLive FROM traces WHERE sourceId=?',record.sourceId)?.isLive === 0));
    t.mock.timers.enable({apis:['Date'],now:Date.parse('2027-01-01T00:00:00Z')});
    await history.scan(scopeId);
    const expired = result.records[0]!;
    store.db.prepare('UPDATE traces SET createdAt=?,isLive=1 WHERE sourceId=?').run('2025-01-01T00:00:00.000Z',expired.sourceId);
    assert.equal(store.expireLiveTraces(new Deliveries(store)),1);
    const retained = await history.materializeSelected(scopeId,selected.turns,stamp(10));
    assert.deepEqual(retained,{records:result.records.slice(1),skipped:0});
    const explicit = await history.materialize(scopeId);
    assert.ok(!explicit.some(record => record.sourceId === expired.sourceId));
    assert.ok(retained.records.every(record => explicit.some(item => record.sourceId === item.sourceId)));
    assert.equal(store.row('SELECT id FROM traces WHERE sourceId=?',expired.sourceId),undefined);

});

test('Kimi rechecks session ownership against the latest index revision before materialization', async t => {
    const home=await mkdtemp(join(tmpdir(),'pm-history-kimi-')), directory=join(home,'.kimi-code/sessions/A');
    await mkdir(join(directory,'agents','main'),{recursive:true});
    const store=new Store(':memory:'), history=new HistoryService(store,{home});
    t.after(async()=>{history.close();store.close();await rm(home,{recursive:true,force:true});});
    const {scopeId}=store.bindProject('P','/project','s','http://fixture','kimi-code');
    const from='2026-12-01T00:00:00.000Z', cutoff='2026-12-02T00:00:00.000Z';
    const index=join(home,'.kimi-code/session_index.jsonl');
    const entry=(cwd:string)=>JSON.stringify({sessionId:'A',sessionDir:directory,workDir:cwd})+'\n';
    await writeFile(index,entry('/project'));
    await writeFile(join(directory,'agents/main/wire.jsonl'),[
        {id:'q',type:'message',timestamp:from,message:{role:'user',content:'q'}},
        {id:'a',type:'message',timestamp:from,message:{role:'assistant',content:'a'}},
        {type:'turn.completed',timestamp:from},
    ].map(x=>JSON.stringify(x)).join('\n'));
    const selected=await history.selectTurns(scopeId,from,cutoff,100);
    assert.equal(selected.turns.length,1);
    await writeFile(index,entry('/project')+entry('/other'));
    assert.deepEqual(await history.materializeSelected(scopeId,selected.turns,cutoff),{records:[],skipped:1});
    assert.equal(store.row('SELECT COUNT(*) n FROM traces')?.n,0);
});

test('expiry between selecting a local turn and reading it preserves and verifies the remaining messages', async t => {
    const store = new Store(':memory:'), history = new HistoryService(store), deliveries = new Deliveries(store);
    t.after(() => { history.close(); store.close(); });
    const {scopeId} = store.bindProject('P','/project','S','http://fixture','cursor-cli');
    const session = store.registerSession({agentType:'cursor-cli',nativeSessionId:'local',cwd:'/project'});
    const turn = store.startTurn(session.id,'mixed');
    const time = '2025-01-05T10:00:00.000Z';
    for (const [id, role, isLive] of [['u','user',1],['a','assistant',0]] as const) {
        store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,isLive) VALUES(?,?,?,?,?,?,?)')
            .run(session.id,String(turn.id),id,'{}',JSON.stringify({role,content:'private '+id,chat_time:time}),time,isLive);
    }
    store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(time,String(turn.id));
    const selected = await history.selectTurns(scopeId,time,time,1);
    assert.equal(selected.turns.length,1);
    assert.ok(!JSON.stringify(selected).includes('private'));
    t.mock.timers.enable({apis:['Date'], now:Date.parse('2025-05-01T00:00:00Z')});
    assert.equal(store.expireLiveTraces(deliveries),1);
    assert.deepEqual(await history.materializeSelected(scopeId,selected.turns,time),
        {records:[{nativeSessionId:'local',sourceId:'a'}],skipped:0});
    store.db.prepare("UPDATE traces SET message=json_set(message,'$.content','changed') WHERE sourceId='a'").run();
    assert.deepEqual(await history.materializeSelected(scopeId,selected.turns,time),{records:[],skipped:1});
});

test('OpenCode native history rereads only surviving parts of an assistant message', async t => {
    const home = await mkdtemp(join(tmpdir(),'pm-history-opencode-'));
    const directory = join(home,'.local/share/opencode');
    await mkdir(directory,{recursive:true});
    const db = new DatabaseSync(join(directory,'opencode.db')), time = '2025-01-05T10:00:00.000Z';
    db.exec('CREATE TABLE session(id TEXT,directory TEXT); CREATE TABLE message(id TEXT,session_id TEXT,data TEXT,time_created INTEGER); CREATE TABLE part(id TEXT,message_id TEXT,data TEXT,time_created INTEGER);');
    db.prepare('INSERT INTO session VALUES(?,?)').run('session','/project');
    for (const [index,id] of ['q','a'].entries()) {
        db.prepare('INSERT INTO message VALUES(?,?,?,?)').run(id,'session',JSON.stringify({role:index?'assistant':'user',
            time:{created:Date.parse(time),completed:Date.parse(time)}}),Date.parse(time)+index);
    }
    for (const [index,[id,parent,body]] of [['p1','q','prompt'],['p2','a','expired-part'],['p3','a','retained-part']].entries()) {
        db.prepare('INSERT INTO part VALUES(?,?,?,?)').run(id,parent,JSON.stringify({type:'text',text:body}),index);
    }
    db.close();
    const store = new Store(':memory:'), history = new HistoryService(store,{home}), deliveries = new Deliveries(store);
    t.after(async () => { history.close(); store.close(); await rm(home,{recursive:true,force:true}); });
    const {scopeId} = store.bindProject('P','/project','S','http://fixture','opencode-v1');
    const session = store.registerSession({agentType:'opencode-v1',nativeSessionId:'session',cwd:'/project'});
    const liveTurn = store.startTurn(session.id,'q');
    const id = 'message:a:text:p2';
    store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,isLive) VALUES(?,?,?,?,?,?,1)')
        .run(session.id,String(liveTurn.id),id,'{}',JSON.stringify({role:'assistant',content:'expired-part',chat_time:time}),time);
    t.mock.timers.enable({apis:['Date'],now:Date.parse('2025-05-01T00:00:00Z')});
    const selected = await history.selectTurns(scopeId,time,time,1);
    await history.scan(scopeId);
    assert.equal(selected.turns.length,1);
    assert.equal(store.expireLiveTraces(deliveries),1);
    const survivors = ['message:q','message:a:text:p3'];
    assert.deepEqual((await history.materializeSelected(scopeId,selected.turns,time)).records.map(record=>record.sourceId),survivors);
    assert.deepEqual((await history.materialize(scopeId)).map(record=>record.sourceId),survivors);
    assert.deepEqual((await history.selectTurns(scopeId,time,time,1)).turns.map(turn=>turn.turnKey),['q']);
    assert.ok(store.rows('SELECT raw,message,isLive FROM traces').every(row=>row.isLive===0 && !JSON.stringify(row).includes('expired-part')));
});

test('a WorkBuddy native final reply cannot reimport its expired Stop fallback under a second ID', async t => {
    const home = await mkdtemp(join(tmpdir(),'pm-history-workbuddy-')), directory = join(home,'.workbuddy/projects/test');
    await mkdir(directory,{recursive:true});
    const store = new Store(':memory:'), history = new HistoryService(store,{home}), deliveries = new Deliveries(store);
    t.after(async () => { history.close(); store.close(); await rm(home,{recursive:true,force:true}); });
    const time = '2025-01-05T10:00:00.000Z', cwd = '/project', sessionId = 's', generation_id = 't';
    const {scopeId} = store.bindProject('P',cwd,'S','http://fixture','workbuddy');
    const session = store.registerSession({agentType:'workbuddy',nativeSessionId:sessionId,cwd});
    const turn = store.startTurn(session.id,generation_id);
    store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,isLive) VALUES(?,?,?,?,?,?,1)')
        .run(session.id,String(turn.id),'workbuddy:s:t:answer','{"hook_event_name":"Stop"}',
            JSON.stringify({role:'assistant',content:'expired reply',chat_time:time}),time);
    await writeFile(join(directory,'source.jsonl'),[
        {id:sessionId,sessionId,cwd},
        {id:'q',type:'message',role:'user',sessionId,generation_id,timestamp:time,content:'prompt',providerData:{startsNewUserRequest:true}},
        {id:'a',type:'message',role:'assistant',sessionId,generation_id,timestamp:time,status:'completed',content:'expired reply'},
    ].map(row=>JSON.stringify(row)).join('\n'));
    t.mock.timers.enable({apis:['Date'],now:Date.parse('2025-05-01T00:00:00.000Z')});
    const selected = await history.selectTurns(scopeId,time,time,1);
    await history.scan(scopeId);
    assert.equal(selected.turns.length,1);
    assert.equal(store.expireLiveTraces(deliveries),1);
    const result = await history.materializeSelected(scopeId,selected.turns,time);
    assert.deepEqual(result,{records:[{nativeSessionId:'s',sourceId:'workbuddy:s:t:user'}],skipped:0});
    assert.deepEqual(await history.materialize(scopeId),result.records);
    assert.deepEqual(store.rows('SELECT sourceId FROM traces').map(row=>row.sourceId),['workbuddy:s:t:user']);
});
