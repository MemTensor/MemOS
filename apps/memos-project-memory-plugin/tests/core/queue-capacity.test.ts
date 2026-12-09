import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { Configuration } from '../../src/config/config.ts';
import { PluginService } from '../helpers/configured-service.ts';

test('a full queue retains only a turn marker and restores its original binding after restart', t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-queue-capacity-'));
    const path = join(dir,'memory.sqlite'), config = new Configuration(dir);
    let store = new Store(path, config), deliveries = new Deliveries(store);
    t.after(() => { store.close(); rmSync(dir, {recursive:true,force:true}); });
    for (const id of ['A','B','C']) store.setSpaceDomains(config.value.baseUrl,id,['编程']);
    const project = store.bindProject('P','/p','A',config.value.baseUrl,'pi');
    store.bind(project.scopeId,'B',config.value.baseUrl);
    const session = store.registerSession({agentType:'pi',cwd:'/p',nativeSessionId:'session'});
    const record = (key: string) => {
        store.startTurn(session.id,key);
        store.capture(session.id,[{sourceId:key,raw:{role:'user',content:key,timestamp:'2099-01-01T00:00:00Z'}}]);
        store.finalizeTurn(session.id,key);
    };
    record('first'); deliveries.queueLive();
    assert.equal(store.row('SELECT COUNT(*) AS n FROM batch_deliveries')!.n,2);
    const first = store.batches()[0]!;
    store.db.prepare(`WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<9998)
        INSERT INTO batch_deliveries(batchId,connectionId,baseUrl,spaceId,kind,status,taskId)
        SELECT ?,?,?,'load-'||i,'live','pending',NULL FROM n`).run(first.id,first.connectionId,config.value.baseUrl);
    record('deferred'); deliveries.queueLive();
    assert.equal(store.row('SELECT COUNT(*) AS n FROM batch_deliveries')!.n,10000);
    assert.equal(store.row('SELECT messages FROM batches WHERE id<>?',first.id)!.messages,'[]');
    store.unbind(project.scopeId,'B'); store.bind(project.scopeId,'B',config.value.baseUrl); store.bind(project.scopeId,'C',config.value.baseUrl);
    store.close(); store = new Store(path,config); deliveries = new Deliveries(store);
    store.db.exec("DELETE FROM batch_deliveries WHERE spaceId LIKE 'load-%'");
    deliveries.queueLive(); deliveries.queueLive();
    const restored = store.rows('SELECT d.spaceId,b.messages FROM batch_deliveries d JOIN batches b ON b.id=d.batchId WHERE b.id<>?',first.id);
    assert.deepEqual(restored.map(r=>r.spaceId),['A']);
    assert.equal(JSON.parse(String(restored[0]!.messages))[0].content,'deferred');
});

test('shared snapshots consume bytes once; history waits at the prospective UTF-8 size and resumes with the same binding', t => {
    const store = new Store(':memory:'), deliveries = new Deliveries(store);
    t.after(() => store.close());
    for (const id of ['A','B']) store.setSpaceDomains('http://fixture',id,['编程']);
    const project = store.bindProject('P','/p','A','http://fixture','pi');
    store.bind(project.scopeId,'B','http://fixture');
    const session = store.registerSession({agentType:'pi',cwd:'/p',nativeSessionId:'s'});
    const record = (key: string) => {
        store.startTurn(session.id,key);
        store.capture(session.id,[{sourceId:key,raw:{role:'user',content:key,timestamp:'2099-01-01T00:00:00Z'}}]);
        store.finalizeTurn(session.id,key);
        return {nativeSessionId:'s',sourceId:key};
    };
    record('共享'); deliveries.queueLive();
    const batch = store.batches()[0]!;
    const bytes = Buffer.byteLength(JSON.stringify(batch.messages));
    assert.deepEqual(deliveries.queueUsage(), {targets:2, bytes});
    assert.equal(deliveries.canQueue(1,512*1024*1024-bytes), true);
    assert.equal(deliveries.canQueue(1,512*1024*1024-bytes+1), false);
    const item = record('第二轮');
    store.db.prepare("UPDATE batches SET status='manual' WHERE id<>?").run(batch.id);
    const fill = t.mock.method(deliveries,'queueUsage',()=>({targets:2,bytes:512*1024*1024-1}));
    const steps = deliveries.historyBatches(project.scopeId,['A'],[item]);
    assert.equal(typeof steps.next().value,'number');
    assert.equal(store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE kind='history'")!.n,0);
    fill.mock.restore();
    assert.equal(typeof steps.next().value,'string');
    assert.equal(steps.next().done,true);
    assert.equal(store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE kind='history'")!.n,1);
});

test('a saturated explicit history job stays dormant across sync passes and resumes after capacity returns', async t => {
    const dir = mkdtempSync(join(tmpdir(),'pm-history-capacity-'));
    const service = new PluginService(dir,{codexRoots:[]});
    t.after(async () => { await service.close(); rmSync(dir,{recursive:true,force:true}); });
    service.configure({apiKey:'fixture'});
    service.store.setSpaceDomains(service.config.value.baseUrl,'A',['编程']);
    const scope = service.store.bindProject('P','/p','A',service.config.value.baseUrl,'pi');
    await service.history.refresh(scope.scopeId);
    const materialize = t.mock.method(service.history,'materializeSessions');
    const full = t.mock.method(service.deliveries,'queueUsage',()=>({targets:10_000,bytes:10_000}));
    await service.uploadHistory(scope.scopeId);
    await service.sync();
    assert.equal(materialize.mock.callCount(),0);
    full.mock.restore();
    await service.sync();
    assert.equal(materialize.mock.callCount(),1);
});

test('more than 10,000 legacy unclaimed snapshots can start draining without existing receipts', t => {
    const store = new Store(':memory:'), deliveries = new Deliveries(store);
    t.after(() => store.close());
    for (const id of ['A','B']) store.setSpaceDomains('http://fixture',id,['编程']);
    const project = store.bindProject('P','/p','A','http://fixture','pi');
    store.bind(project.scopeId,'B','http://fixture');
    const session = store.registerSession({agentType:'pi',cwd:'/p',nativeSessionId:'s'});
    store.startTurn(session.id,'old');
    store.capture(session.id,[{sourceId:'old',raw:{role:'user',content:'old',timestamp:'2099-01-01T00:00:00Z'}}]);
    store.finalizeTurn(session.id,'old');
    const original = store.batches()[0]!;
    store.db.exec('UPDATE batches SET spaceIds=NULL');
    store.db.prepare(`WITH RECURSIVE n(i) AS (VALUES(1) UNION ALL SELECT i+1 FROM n WHERE i<10000)
        INSERT INTO batches(id,sessionId,objectId,messages,status,createdAt)
        SELECT 'old-'||i,?,?,?,'pending','2100-01-01' FROM n`).run(session.id,project.scopeId,JSON.stringify(original.messages));
    // Exercise admission of the first real candidate; keep the other 10,000 frozen bodies as the backlog.
    const candidates = store.liveCandidates.bind(store);
    t.mock.method(store,'liveCandidates',function* (status: 'pending' | 'deferred') {
        for (const candidate of candidates(status)) { yield candidate; break; }
    });
    deliveries.queueLive();
    assert.deepEqual(deliveries.pending().map(row => row.spaceId).sort(), ['A','B']);
    assert.deepEqual(JSON.parse(String(deliveries.pending()[0]!.messages)), original.messages);
    assert.equal(store.row("SELECT COUNT(*) n FROM batches WHERE id LIKE 'old-%' AND status='pending'")!.n,10000);
    deliveries.queueLive();
    assert.equal(deliveries.pending().length,2);
});
