import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { Store, PluginService } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';

const start = Date.parse('2024-01-01T03:00:00Z');
const day = 86400000;
test('retire old turns individually, retain current scope and shared native aliases, and roll back as a unit', t => {
    t.mock.timers.enable({apis:['Date'],now:start});
    const store = new Store(':memory:');
    new Deliveries(store);
    t.after(()=>store.close());
    const {scopeId} = store.bindProject('project',store.home!,'A','http://fixture','pi');
    const session = store.registerSession({agentType:'pi',nativeSessionId:'one',cwd:store.home!});
    const key = 'x'.repeat(100);
    const old = store.startTurn(session.id,key);
    store.db.prepare('UPDATE turns SET completedAt=?').run(new Date().toISOString());
    t.mock.timers.tick(120*day);
    const fresh = store.startTurn(session.id,'new');
    const other = store.registerSession({agentType:'pi',nativeSessionId:'two',cwd:store.home!});
    store.startTurn(other.id,key);
    store.db.exec("CREATE TRIGGER reject_delete BEFORE DELETE ON turns BEGIN SELECT RAISE(ABORT,'forced'); END");
    assert.throws(()=>store.pruneMetadata(),/forced/);
    assert.ok(store.row('SELECT 1 FROM turns WHERE id=?',old.id));
    store.db.exec('DROP TRIGGER reject_delete');
    store.pruneMetadata();
    assert.equal(store.row('SELECT 1 FROM turns WHERE id=?',old.id),undefined);
    assert.equal(store.session(session.id)?.currentTurnId,fresh.id);
    assert.ok(store.row("SELECT 1 FROM internal_id_values WHERE kind='turn'"));
    t.mock.timers.tick(120*day);
    store.pruneMetadata();
    for (const table of ['turns','local_turn_state','sessions','tasks'])
        assert.equal(store.row('SELECT count(*) n FROM '+table)?.n,0,table);
    assert.equal(store.row("SELECT 1 FROM internal_id_values WHERE kind='turn'"),undefined);
    assert.deepEqual(store.binding(scopeId)?.spaceIds,['A']);
    assert.deepEqual(store.rows('PRAGMA foreign_key_check'),[]);
});

test('bounded recovery expires abandoned work on reopen only when opted in and does not resend unknown outcomes',async t=>{
    t.mock.timers.enable({apis:['Date'],now:start});
    const dir=mkdtempSync(join(tmpdir(),'pm-stalled-'));
    const open=(expireStalledUploads=false)=>new PluginService(dir,{codexRoots:[],expireStalledUploads});
    let service=open();
    t.after(async()=>{await service.stop();rmSync(dir,{force:true,recursive:true});});
    const store=service.store;
    const {scopeId}=store.bindProject('project',dir,'A',service.config.value.baseUrl,'pi');
    const session=store.registerSession({agentType:'pi',nativeSessionId:'one',cwd:dir});
    for(const id of ['unknown','waiting','deferred','unassigned','active']) {
        const turn=store.startTurn(session.id,id);
        store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(new Date().toISOString(),turn.id);
        store.db.prepare(`INSERT OR REPLACE INTO local_turn_state(conversationId,uploadTargets,captureStatus,connectionId)
          SELECT ?,json_array(json_object('spaceId',spaceId,'boundAt',boundAt)),'complete',connectionId FROM bindings WHERE objectId=?`).run(turn.id,scopeId);
        store.db.prepare(`INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,batchId,isLive)
          VALUES(?,?,?,'{}','{"role":"user","content":"hello"}',?,?,1)`).run(session.id,turn.id,id,new Date().toISOString(),id==='unassigned'?null:id);
        if (id==='unassigned') continue;
        store.db.prepare(`INSERT INTO batches(id,sessionId,conversationId,objectId,messages,status,createdAt,spaceIds)
          VALUES(?,?,?,?,'[]',?,?,'["A"]')`).run(id,session.id,turn.id,scopeId,id==='deferred'?id:'pending',new Date().toISOString());
        if (id==='deferred') continue;
        store.db.prepare(`INSERT INTO batch_deliveries(batchId,baseUrl,spaceId,kind,status,connectionId,enqueuedAt,acceptanceUnknown)
          SELECT ?,baseUrl,spaceId,'live',?,connectionId,?,? FROM bindings WHERE objectId=?`)
          .run(id,id==='unknown'?'blocked':'pending',id==='active'?start+99*day:start,Number(id==='unknown'),scopeId);
    }
    store.db.prepare(`INSERT INTO auto_history_jobs(scopeId,spaceId,cutoff,windowStart,turnLimit)
        SELECT objectId,spaceId,boundAt,boundAt,10 FROM bindings WHERE objectId=?`).run(scopeId);
    await service.stop();
    t.mock.timers.tick(100*day);
    service=open();
    assert.equal(service.store.row('SELECT count(*) n FROM auto_history_jobs')?.n,1);
    assert.equal(service.store.row('SELECT sum(acceptanceUnknown) n FROM batch_deliveries')?.n,1);
    await service.stop();
    service=open(true);
    assert.equal(service.store.row('SELECT count(*) n FROM auto_history_jobs')?.n,0);
    assert.equal(service.store.batch('active')?.status,'pending');
    for (const id of ['unknown','waiting','deferred']) assert.equal(service.store.batch(id)?.status,'expired',id);
    service.store.preparePendingUploads();
    assert.equal(service.store.row("SELECT count(*) n FROM batches WHERE status='pending'")?.n,1);
    await service['pruneTraces']();
    assert.deepEqual(service.store.rows('SELECT sourceId FROM traces').map(r=>r.sourceId),['active']);
    assert.deepEqual(service.store.rows('PRAGMA foreign_key_check'),[]);
});

test('365 days of accepted uploads: history stabilizes, independently verifiable markers drain on reinstall',async t=>{
    t.mock.timers.enable({apis:['Date'],now:start});
    const dir=mkdtempSync(join(tmpdir(),'pm-year-'));
    const service=new PluginService(dir,{codexRoots:[]});
    t.after(async()=>{await service.stop();rmSync(dir,{force:true,recursive:true});});
    const {store,deliveries}=service, {db}=store;
    const {scopeId}=store.bindProject('project',dir,'A',service.config.value.baseUrl,'pi');
    const session=store.registerSession({agentType:'pi',nativeSessionId:'year',cwd:dir});
    const sweep=()=>{
        while(store.expireLiveTraces(deliveries)) {}
        store.pruneMetadata();
    };
    const counts=()=>Object.fromEntries(store.rows("SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
        .map(({name})=>[name,Number(store.row('SELECT count(*) n FROM '+name)?.n)]));
    for(let i=1;i<=365;i++){
        const time=new Date().toISOString(), key='turn-'+i;
        const turn=store.startTurn(session.id,key);
        db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(time,turn.id);
        db.prepare("INSERT INTO batches(id,sessionId,objectId,conversationId,messages,status,createdAt) VALUES(?,?,?,?,'[]','accepted',?)")
            .run(key,session.id,scopeId,turn.id,time);
        db.prepare(`INSERT INTO batch_deliveries(batchId,baseUrl,spaceId,kind,status,connectionId,enqueuedAt,acceptedAt,taskId)
            SELECT ?,baseUrl,spaceId,'live','accepted',connectionId,?,?,? FROM bindings WHERE objectId=?`)
            .run(key,Date.now(),Date.now(),key,scopeId);
        db.prepare("INSERT INTO history_receipts(batchId,turnId,sourceKey,digest,start,end,temporary) VALUES(?,?,?,'digest',0,1,0)").run(key,turn.id,key);
        db.prepare(`INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,batchId,createdAt,isLive)
            VALUES(?,?,?,'{}',?,?,?,1)`).run(session.id,turn.id,key,JSON.stringify({role:'user',content:key,chat_time:time}),key,time);
        store.diagnostic(key);
        sweep();
        if([30,90,180,365].includes(i)){
            const c=counts();
            t.diagnostic(JSON.stringify({day:i,traces:c.traces,turns:c.turns,batches:c.batches,history_receipts:c.history_receipts,
                expired_trace_sources:c.expired_trace_sources,diagnostics:c.diagnostics,
                usedPages:Number(store.row('PRAGMA page_count')?.page_count)-Number(store.row('PRAGMA freelist_count')?.freelist_count)}));
            assert.ok(c.traces<=8 && c.history_receipts<=93 && c.batches<=93 && c.turns<=93 && c.diagnostics<=7);
        }
        t.mock.timers.tick(day);
    }
    t.mock.timers.tick(10*day);
    sweep();
    t.mock.timers.tick(190*day);
    sweep();
    const stopped=counts();
    t.diagnostic('stopped '+JSON.stringify(stopped));
    for(const table of ['traces','turns','batches','batch_deliveries','history_receipts','diagnostics','local_turn_state'])
        assert.equal(stopped[table],0,table);
    // A timestamp alone is not proof that every older message was seen.
    assert.equal(stopped.expired_trace_sources,365);
    assert.equal(stopped.sessions+stopped.tasks,0);
    db.prepare("UPDATE agent_capture_periods SET startedAt=? WHERE agentType='pi'").run(new Date().toISOString());
    for(let i=0;i<3;i++) sweep();
    const retired=counts();
    t.diagnostic('new installation '+JSON.stringify(retired));
    for(const table of ['expired_trace_sources','sessions','tasks']) assert.equal(retired[table],0,table);
    assert.equal(retired.bindings,1);
    assert.deepEqual(store.rows('PRAGMA foreign_key_check'),[]);
    assert.equal(store.row('PRAGMA integrity_check')?.integrity_check,'ok');
});

test('expired ownership does not authorize a project status even when another Space keeps the batch',async t=>{
    const {taskStatus}=await import('../../src/server/task-status.ts');
    t.mock.timers.enable({apis:['Date'],now:start});
    const dir=mkdtempSync(join(tmpdir(),'pm-task-'));
    const service=new PluginService(dir,{codexRoots:[]});
    t.after(async()=>{await service.stop();rmSync(dir,{force:true,recursive:true});});
    const {store}=service;
    const {scopeId}=store.bindProject('project',dir,'A',service.config.value.baseUrl,'pi');
    const session=store.registerSession({agentType:'pi',nativeSessionId:'owner',cwd:dir});
    const scope=store.memory.get(scopeId)!;
    store.db.prepare("INSERT INTO batches(id,sessionId,objectId,messages,status,createdAt) VALUES('shared',?,?,'[]','pending',?)")
        .run(session.id,scopeId,new Date().toISOString());
    store.db.prepare(`INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,taskId,acceptedAt)
        VALUES('shared','local',?,'A','live','accepted','task',?),('shared','local',?,'B','live','pending',NULL,NULL)`)
        .run(scope.connectionId,Date.now(),scope.connectionId);
    t.mock.timers.tick(100*day);
    store.pruneMetadata();
    assert.ok(store.batch('shared'));
    let queried=false;
    service.cloud.taskStatus=async()=>{queried=true; throw new Error('unexpected query');};
    assert.equal((await taskStatus(service,{task_id:'task'},scope,()=>{})).status,'OUT_OF_SCOPE');
    assert.equal(queried,false);
    service.personal.execute=async()=>({ok:true,status:'SUCCESS',error:null,data:{code:0,data:{space_id:'A',task_id:'task'}}});
    assert.equal((await taskStatus(service,{task_id:'task'})).status,'NOT_BOUND');
    store.db.exec("DELETE FROM batch_deliveries WHERE spaceId='B'");
    store.db.exec("UPDATE batches SET status='accepted'");
    store.pruneMetadata();
    assert.equal(store.batch('shared'),undefined);
    assert.equal((await taskStatus(service,{task_id:'task'})).status,'NOT_BOUND');
    service.personal.execute=async()=>({ok:true,status:'SUCCESS',error:null,data:{code:0,data:{task_id:'mine'}}});
    assert.equal((await taskStatus(service,{task_id:'mine'})).status,'SUCCESS');
});

test('detached Codex executions exit after the source, event, context and map are gone',t=>{
    const store=new Store(':memory:');
    new Deliveries(store);
    t.after(()=>store.close());
    store.db.exec(`INSERT INTO codex_execution_sources VALUES
        ('gone','native','old','root',NULL,'2020-01-01',NULL,'failed','[]','[]'),
        ('latest','native','new','new',NULL,'2020-01-01',NULL,'running','[]','[]');
        INSERT INTO codex_source_meta VALUES('latest','native','/project',NULL,NULL,'user','2020-01-01','[]')`);
    store.pruneMetadata();
    assert.deepEqual(store.rows('SELECT nativeTurnId FROM codex_execution_sources'),[{nativeTurnId:'new'}]);
    store.db.exec("DELETE FROM codex_source_meta WHERE sourcePath='latest'");
    store.pruneMetadata();
    assert.equal(store.row('SELECT 1 FROM codex_execution_sources'),undefined);
});

test('an in-flight acknowledgement and another destination survive the optional recovery deadline',async t=>{
    t.mock.timers.enable({apis:['Date'],now:start});
    const dir=mkdtempSync(join(tmpdir(),'pm-late-'));
    const service=new PluginService(dir,{codexRoots:[],expireStalledUploads:true});
    t.after(async()=>{await service.stop();rmSync(dir,{force:true,recursive:true});});
    const {store,deliveries}=service;
    const {scopeId}=store.bindProject('project',dir,'A',service.config.value.baseUrl,'pi');
    const session=store.registerSession({agentType:'pi',nativeSessionId:'in-flight',cwd:dir});
    store.db.prepare("INSERT INTO batches(id,sessionId,objectId,messages,status,createdAt) VALUES('inflight',?,?,'[]','pending',?)")
        .run(session.id,scopeId,new Date().toISOString());
    const connectionId=store.connectionId();
    const add=store.db.prepare(`INSERT INTO batch_deliveries(batchId,baseUrl,connectionId,spaceId,kind,status,enqueuedAt)
        VALUES('inflight','local',?,?,'live','pending',?)`);
    add.run(connectionId,'A',start);
    add.run(connectionId,'B',start);
    const a={batchId:'inflight',connectionId,spaceId:'A'};
    deliveries.update(a,{status:'sending',attempts:1});
    t.mock.timers.tick(100*day);
    add.run(connectionId,'C',Date.now());
    deliveries.expireStalled('inflight');
    assert.equal(store.row("SELECT status FROM batch_deliveries WHERE spaceId='A'")?.status,'sending');
    deliveries.update(a,{status:'accepted',taskId:'late'});
    deliveries.expireStalled();
    assert.deepEqual(store.rows('SELECT status FROM batch_deliveries ORDER BY spaceId').map(r=>r.status),['accepted','expired','pending']);
    const stamp=Date.now();
    t.mock.timers.tick(day);
    deliveries.update(a,{status:'completed'});
    assert.equal(store.row("SELECT acceptedAt FROM batch_deliveries WHERE spaceId='A'")?.acceptedAt,stamp);
    assert.equal(store.batch('inflight')?.status,'pending');
});
