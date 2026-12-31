import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { AutomaticHistory } from '../../src/server/automatic-history.ts';
import { HistoryService } from '../../src/server/history.ts';

const at = new Date(2028,4,31,12), boundary = new Date(2028,1,29,12);
const old = new Date(boundary.getTime()-1).toISOString();

function fixture(t: TestContext) {
    t.mock.timers.enable({apis:['Date'],now:at});
    const store = new Store(':memory:'), deliveries = new Deliveries(store);
    t.after(() => store.close());
    const {scopeId} = store.bindProject('project','/project','A','http://fixture','pi');
    const session = store.registerSession({agentType:'pi',nativeSessionId:'native',cwd:'/project'});
    const batch = (id:string, createdAt=old) => {
        store.db.prepare("INSERT INTO batches(id,sessionId,objectId,messages,status,createdAt) VALUES(?,?,?,'[]','accepted',?)")
            .run(id,session.id,scopeId,createdAt);
        store.db.prepare(`INSERT INTO batch_deliveries(batchId,connectionId,baseUrl,spaceId,kind,status,taskId,enqueuedAt)
            SELECT ?,connectionId,baseUrl,spaceId,'history','accepted','task',? FROM bindings WHERE objectId=?`)
            .run(id,Date.parse(createdAt),scopeId);
    };
    const receipt = (id:string,key:string,completedAt:string|null,roundAt?:string) => {
        const turn = store.startTurn(session.id,key,false);
        store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(completedAt,turn.id);
        if (roundAt) store.db.prepare(`INSERT INTO codex_rounds(conversationId,ownerSessionId,rootTurnId,completedAt,executionStatus,captureStatus,eventSetHash,gaps)
            VALUES(?,?,?,?,'completed','complete','hash','[]')`).run(turn.id,session.id,key,roundAt);
        store.db.prepare(`INSERT INTO history_receipts(batchId,turnId,sourceKey,digest,start,end,temporary)
            VALUES(?,?,?,'digest',0,1,0)`).run(id,turn.id,key);
        return turn.id;
    };
    const keys = () => store.rows('SELECT DISTINCT sourceKey FROM history_receipts ORDER BY 1').map(r=>r.sourceKey);
    return {store,deliveries,scopeId,session,batch,receipt,keys};
}

test('receipt age is per turn, including Codex completion, leap day equality, invalid clocks and late imports',t=>{
    const {store,batch,receipt,keys}=fixture(t);
    batch('mixed');
    receipt('mixed','ordinary',old);
    receipt('mixed','leap',boundary.toISOString());
    receipt('mixed','codex',null,boundary.toISOString());
    receipt('mixed','codexLater',old,boundary.toISOString());
    receipt('mixed','nativeLater',boundary.toISOString(),old);
    receipt('mixed','invalid','invalid');
    receipt('mixed','future','9999-01-01');
    batch('import',at.toISOString());
    receipt('import','importedOld',old);
    receipt('import','fallback',null);
    store.pruneMetadata();
    assert.deepEqual(keys(),['codex','codexLater','fallback','leap','nativeLater']);
    t.mock.timers.tick(1);
    store.pruneMetadata();
    assert.deepEqual(keys(),['fallback']);
    assert.equal(store.batch('mixed'),undefined);
    assert.ok(store.batch('import'));
});

test('a frozen manifest protects its own remaining turns and destinations only',t=>{
    const {store,deliveries,scopeId,session,batch,receipt,keys}=fixture(t);
    const history=new HistoryService(store), automatic=new AutomaticHistory(store,history,deliveries,{});
    batch('shared');
    const selected = receipt('shared','selected',old);
    receipt('shared','done',old);
    receipt('shared','otherSpace',old);
    receipt('shared','otherAccount',old);
    store.db.exec(`UPDATE history_receipts SET targets=json_array(json_array('other','A')) WHERE sourceKey='otherAccount';
        UPDATE history_receipts SET targets=json_array(json_array((SELECT connectionId FROM bindings LIMIT 1),'B')) WHERE sourceKey='otherSpace'`);
    const turns=JSON.stringify([{localId:selected,sessionId:session.nativeSessionId,turnKey:'selected',completedAt:old},
        {sessionId:session.nativeSessionId,turnKey:'otherSpace'}, {sessionId:session.nativeSessionId,turnKey:'otherAccount'}]);
    store.db.prepare(`INSERT INTO auto_history_jobs(scopeId,spaceId,cutoff,windowStart,turnLimit,phase)
        SELECT objectId,spaceId,boundAt,'2028-02-01',100,'upload' FROM bindings WHERE objectId=?`).run(scopeId);
    store.db.prepare('INSERT INTO auto_history_sessions SELECT id,1,? FROM auto_history_jobs').run(turns);
    store.pruneMetadata();
    assert.deepEqual(keys(),['selected']);
    store.db.exec("UPDATE auto_history_jobs SET phase='failed'");
    store.pruneMetadata();
    assert.deepEqual(keys(),['selected']);
    store.db.exec("UPDATE auto_history_jobs SET phase='done'");
    store.pruneMetadata();
    assert.deepEqual(keys(),[]);
    assert.equal(store.batch('shared'),undefined);
    automatic.close(); history.close();
});

test('scan and recoverable failures retain only the frozen time window of the bound account',t=>{
    const {store,deliveries,scopeId,batch,receipt,keys}=fixture(t);
    const history=new HistoryService(store), automatic=new AutomaticHistory(store,history,deliveries,{});
    t.after(()=>{automatic.close();history.close();});
    batch('scan');
    receipt('scan','inside',old);
    receipt('scan','before','2028-01-31');
    store.db.prepare(`INSERT INTO auto_history_jobs(scopeId,spaceId,cutoff,windowStart,turnLimit,phase)
        SELECT objectId,spaceId,boundAt,'2028-02-01',100,'scan' FROM bindings WHERE objectId=?`).run(scopeId);
    store.pruneMetadata();
    assert.deepEqual(keys(),['inside']);
    store.db.exec("UPDATE auto_history_jobs SET phase='failed'");
    store.pruneMetadata();
    assert.deepEqual(keys(),['inside']);
    store.db.exec("UPDATE batch_deliveries SET connectionId='old'");
    store.pruneMetadata();
    assert.deepEqual(keys(),[]);
});

test('an unresolved target wins over cancellation and an in-flight replay keeps the full layout',t=>{
    const {store,batch,receipt,keys}=fixture(t);
    batch('mixed');
    receipt('mixed','uncertain',old);
    receipt('mixed','sending',old);
    store.db.exec(`UPDATE batch_deliveries SET status='cancelled',taskId=NULL,acceptanceUnknown=1;
        UPDATE history_receipts SET temporary=1,targets=json_array(json_array('other','B')) WHERE sourceKey='sending';
        INSERT INTO batch_deliveries(batchId,connectionId,baseUrl,spaceId,kind,status,enqueuedAt)
        VALUES('mixed','active','url','C','history','sending',0)`);
    store.pruneMetadata();
    assert.deepEqual(keys(),['sending','uncertain']);
    store.db.exec("UPDATE batch_deliveries SET status='expired' WHERE spaceId='C'");
    store.pruneMetadata();
    assert.deepEqual(keys(),['uncertain']);
    store.db.exec("UPDATE batch_deliveries SET status='expired',acceptanceUnknown=0");
    store.pruneMetadata();
    assert.deepEqual(keys(),[]);
    assert.equal(store.batch('mixed'),undefined);
});

test('an old receipt can expire while status ownership or a direct trace link still needs its batch',t=>{
    const {store,batch,receipt,keys,session}=fixture(t);
    batch('lookup'); receipt('lookup','old',old);
    store.db.prepare("UPDATE batch_deliveries SET acceptedAt=? WHERE batchId='lookup'").run(at.getTime());
    batch('link');
    store.db.prepare(`INSERT INTO traces(sessionId,sourceId,raw,message,createdAt,batchId) VALUES(?,'link','{}','{}',?,'link')`)
        .run(session.id,at.toISOString());
    store.pruneMetadata();
    assert.deepEqual(keys(),[]);
    assert.ok(store.batch('lookup'));
    assert.ok(store.batch('link'));
    store.db.exec("DELETE FROM traces WHERE batchId='link'");
    t.mock.timers.tick(100*86400000);
    store.pruneMetadata();
    assert.equal(store.batch('link'),undefined);
    assert.equal(store.batch('lookup'),undefined);
    assert.deepEqual(store.rows('PRAGMA foreign_key_check'),[]);
});

test('the metadata cursor commits atomically and reaches later pages across restarts',t=>{
    const dir=mkdtempSync(join(tmpdir(),'pm-prune-')),path=join(dir,'memory.sqlite');
    let store=new Store(path);
    t.after(()=>{store.close();rmSync(dir,{recursive:true,force:true});});
    new Deliveries(store);
    store.db.exec(`WITH RECURSIVE pages(n) AS (VALUES(1) UNION ALL SELECT n+1 FROM pages WHERE n<501)
        INSERT INTO batches(id,objectId,messages,status,createdAt)
        SELECT cast(n as text),'object','[]','local_only',CASE WHEN n=501 THEN '2000-01-01' ELSE datetime('now') END FROM pages`);
    store.pruneMetadata();
    assert.ok(store.batch('501'));
    store.close(); store=new Store(path); new Deliveries(store);
    store.db.exec("CREATE TRIGGER fail_prune BEFORE DELETE ON batches BEGIN SELECT RAISE(ABORT,'failed prune'); END");
    assert.throws(()=>store.pruneMetadata(),/failed prune/);
    store.db.exec('DROP TRIGGER fail_prune');
    store.pruneMetadata();
    assert.equal(store.batch('501'),undefined);
    assert.equal(store.row('SELECT count(*) n FROM batches')!.n,500);
});

test('a historical duplicate cannot hold an expired live turn, an unbatched live row still does',t=>{
    const {store,deliveries,scopeId,session}=fixture(t);
    const turn = store.startTurn(session.id,'mixed');
    store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(old,turn.id);
    store.db.prepare(`INSERT OR REPLACE INTO local_turn_state(conversationId,connectionId,uploadTargets,captureStatus)
        SELECT ?,connectionId,json_array(json_object('spaceId',spaceId,'boundAt',boundAt)),'complete' FROM bindings WHERE objectId=?`)
        .run(turn.id,scopeId);
    const insert=store.db.prepare(`INSERT INTO traces(sessionId,conversationId,sourceId,message,raw,createdAt,isLive)
        VALUES(?,?,?,'{"role":"assistant","content":"ok"}','{}',?,?)`);
    insert.run(session.id,turn.id,'hist',old,0);
    insert.run(session.id,turn.id,'live',old,1);
    assert.equal(store.expireLiveTraces(deliveries),0);
    store.db.exec("DELETE FROM traces WHERE sourceId='live'");
    assert.equal(store.expireLiveTraces(deliveries),1);
});
