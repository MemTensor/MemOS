import { createHash } from 'node:crypto';
import test from 'node:test';
import assert from 'node:assert/strict';
import { appendFileSync, mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store, PluginService, codexProject } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { CodexCapture } from '../../src/server/codex-capture.ts';

test('source expiry respects the installation, an exact three-month boundary and unclocked rereads', t => {
    const directory = mkdtempSync(join(tmpdir(),'pm-source-expiry-')), path = join(directory,'memory.sqlite');
    t.mock.timers.enable({apis:['Date'], now:new Date('2026-01-10T12:00:00Z')});
    let store = new Store(path);
    t.after(() => { store.close(); rmSync(directory,{recursive:true,force:true}); });
    store.bindProject('fixture',directory,'space','http://fixture','pi');
    const register = () => store.registerSession({agentType:'pi',nativeSessionId:'host',cwd:directory});
    let session = register();
    const capture = (sourceId:string,time?:string) => store.capture(session.id,[{sourceId,nativeTurnId:'turn',raw:{},
        message:{role:'user',content:'message',chat_time:time}}]);
    const time = new Date().toISOString();
    assert.equal(capture('timed',time),1);
    assert.equal(capture('unstamped'),1);
    t.mock.timers.setTime(new Date(2026,0,20,12).getTime());
    assert.equal(store.expireLiveTraces(new Deliveries(store)),2);
    const expired = () => store.viewerSessions().find(s=>s.id===session.id)?.tracesExpired;
    assert.equal(expired(),true);
    // A new installation excludes dated messages from the previous one.
    store.db.prepare("UPDATE agent_capture_periods SET startedAt=? WHERE agentType='pi'").run(new Date().toISOString());
    t.mock.timers.setTime(new Date(2026,3,20,12).getTime());
    store.pruneMetadata();
    assert.equal(store.isExpiredSource('pi','host','timed'),true);
    t.mock.timers.tick(1);
    store.pruneMetadata();
    assert.equal(store.isExpiredSource('pi','host','timed'),false);
    assert.equal(store.isExpiredSource('pi','host','unstamped'),true);
    store.close(); store = new Store(path);
    session = register();
    assert.equal(expired(),true);
    assert.equal(capture('timed',time),0);
    assert.equal(capture('unstamped'),0);
    assert.equal(capture('recent'),1);
    assert.equal(expired(),undefined);
});

test('real source activity expires independently of parser maintenance', t => {
    t.mock.timers.enable({apis:['Date'],now:new Date('2026-05-01T00:00:00Z')});
    const store = new Store(':memory:'), capture = new CodexCapture(store,{codexRoots:[]});
    new Deliveries(store);
    t.after(async()=>{await capture.close();store.close();});
    const old = '2026-01-01T00:00:00Z', recent = new Date().toISOString();
    const native = store.db.prepare("INSERT INTO native_checkpoints(agentType,source,revision,activityAt) VALUES('pi',?,'revision',?)");
    const codex = store.db.prepare('INSERT INTO codex_sources(path,state,nativeSessionId,updatedAt,activityAt) VALUES(?,?,?,?,?)');
    for (const [id,at] of [['old',old],['fresh',recent]]) {
        native.run(id,at);
        codex.run(id,'{}',id,recent,at);
        store.db.prepare("INSERT INTO codex_source_meta VALUES(?,?,'/project',NULL,NULL,'user',?,'[]')").run(id,id,old);
    }
    store.pruneMetadata();
    assert.deepEqual(store.rows('SELECT source FROM native_checkpoints'),[{source:'fresh'}]);
    assert.deepEqual(store.rows('SELECT path FROM codex_sources'),[{path:'fresh'}]);
    assert.deepEqual(store.rows('SELECT sourcePath FROM codex_source_meta'),[{sourcePath:'fresh'}]);
    assert.deepEqual(store.rows('PRAGMA foreign_key_check'),[]);
});

test('a fully validated Codex prefix can outlive individual hashes without swallowing a replacement',async t=>{
    const dir = mkdtempSync(join(tmpdir(),'pm-source-prefix-')), sources = join(dir,'sources');
    mkdirSync(sources);
    let service = new PluginService(join(dir,'data'),{codexRoots:[sources]});
    t.after(async()=>{await service.stop();rmSync(dir,{recursive:true,force:true});});
    const project = codexProject(service.store,dir,['host']);
    service.store.bindProject(project.name,dir,'A',service.config.value.baseUrl,'codex-cli','',false,project);
    service.store.db.exec("UPDATE agent_capture_periods SET startedAt='2025-01-01T00:00:00.000Z'");
    const path = join(sources,'rollout-host.jsonl');
    const row = (type:string,payload:object,ordinal:number) => JSON.stringify({type,payload,timestamp:new Date(Date.UTC(2026,0,1)+1000*ordinal).toISOString()})+'\n';
    const meta=row('session_meta',{id:'host',cwd:dir,source:'cli'},0);
    const turn = (id:string,n:number) => row('event_msg',{type:'task_started',turn_id:id,root_turn_id:id},n)
        +row('response_item',{type:'message',id:id+'-u',role:'user',content:id},n+1)
        +row('response_item',{type:'message',id:id+'-a',role:'assistant',phase:'final_answer',content:id+' done'},n+2)
        +row('event_msg',{type:'task_complete',turn_id:id},n+3);
    writeFileSync(path,meta+turn('expired',1));
    await service.codex.flush(true);
    const {store} = service;
    store.db.exec("UPDATE traces SET createdAt='2000-01-01T00:00:00.000Z'");
    assert.equal(store.expireLiveTraces(service.deliveries),2);
    store.db.exec("UPDATE expired_trace_sources SET evictedAt='2026-01-10T00:00:00.000Z'; UPDATE codex_sources SET activityAt='2026-01-10T00:00:00.000Z'");
    store.pruneMetadata();
    assert.equal(store.row('SELECT count(*) n FROM expired_trace_sources')?.n,0);
    assert.equal(store.row('SELECT count(*) n FROM codex_sources')?.n,0);
    await service.stop();
    service = new PluginService(join(dir,'data'),{codexRoots:[sources]});
    await service.codex.flush(true);
    assert.equal(service.store.row('SELECT count(*) n FROM traces')?.n,0);
    appendFileSync(path,turn('late',10));
    await service.codex.flush(true);
    assert.equal(service.store.row('SELECT count(*) n FROM traces')?.n,2);
    writeFileSync(path,meta+turn('replacement',1));
    await service.codex.flush(true);
    assert.equal(service.store.row("SELECT count(*) n FROM traces WHERE json_extract(message,'$.content')='replacement'")?.n,1);
});

test('legacy hashes keep their original grace period across restarts and learn only native clocks',t=>{
    const dir=mkdtempSync(join(tmpdir(),'pm-source-migration-')), path=join(dir,'memory.sqlite');
    let store=new Store(path);
    t.after(()=>{store.close();rmSync(dir,{recursive:true,force:true});});
    const sourceId='legacy';
    const hash=createHash('sha256').update(sourceId).digest('hex');
    store.db.exec(`DROP TABLE expired_trace_sources;
        CREATE TABLE expired_trace_sources(agentType TEXT,nativeSessionId TEXT,sourceHash TEXT,
        PRIMARY KEY(agentType,nativeSessionId,sourceHash)) WITHOUT ROWID`);
    store.db.prepare("INSERT INTO expired_trace_sources VALUES('pi','s',?)").run(hash);
    store.close();store=new Store(path);
    const first=store.row('SELECT evictedAt,sourceTime FROM expired_trace_sources')!;
    assert.ok(first.evictedAt);
    assert.equal(first.sourceTime,null);
    store.close();store=new Store(path);
    assert.equal(store.isExpiredRecord('pi','s',{sourceId,raw:{createdAt:'2025-01-01'}}),true);
    assert.deepEqual(store.row('SELECT evictedAt,sourceTime FROM expired_trace_sources'),first);
    const time='2025-01-01T00:00:00.000Z';
    assert.equal(store.isExpiredRecord('pi','s',{sourceId,raw:{},message:{role:'user',content:'old',chat_time:time}}),true);
    assert.deepEqual(store.row('SELECT evictedAt,sourceTime FROM expired_trace_sources'),{...first,sourceTime:time});
});
