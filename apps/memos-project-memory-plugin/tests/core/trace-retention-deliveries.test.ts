import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';
import { Store } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';

function fixture(t: TestContext) {
    t.mock.timers.enable({apis: ['Date'], now: Date.parse('2026-12-08T12:00:00Z')});
    const store = new Store(':memory:');
    t.after(() => store.close());
    const deliveries = new Deliveries(store);
    store.setSpaceDomains('http://fixture', 'A', ['编程']);
    const {scopeId} = store.bindProject('project', '/project', 'A', 'http://fixture', 'pi');
    const session = store.registerSession({agentType:'pi',nativeSessionId:'session',cwd:'/project'});
    const turn = store.startTurn(session.id,'turn');
    const append = (sourceId: string, expired = false, text = sourceId) => {
        const message = {role:'user',content:text,chat_time:'2026-12-07T00:00:00.000Z'};
        store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,isLive) VALUES(?,?,?,?,?,?,?)')
            .run(session.id,String(turn.id),sourceId,'{}',JSON.stringify(message),expired ? '2026-07-01T00:00:00.000Z' : new Date().toISOString(),1);
        return {nativeSessionId:'session',sourceId};
    };
    const batch = (id: string) => JSON.parse(String(store.row('SELECT messages FROM batches WHERE id=?', id)!.messages)) as {id:string;content:string;chat_time:string}[];
    const finish = () => store.finalizeTurn(session.id, 'turn', '2026-12-07T00:00:10.000Z');
    return {store,deliveries,scopeId,append,batch,finish};
}

test('mixed live snapshots scrub expired content before fan-out and keep frozen receipts per Space', t => {
    const {store,deliveries,scopeId,append,batch,finish} = fixture(t);
    store.setSpaceDomains('http://fixture','B',['编程']);
    store.bind(scopeId,'B','http://fixture');
    store.db.exec("UPDATE capture_windows SET startedAt='2025-01-01'; UPDATE bindings SET boundAt='2025-01-01'");
    append('expire-before-fan-out', true);
    const first = append('first');
    append('expire-after-fan-out');
    const last = append('last');
    finish();
    const id = String(store.row('SELECT id FROM batches')!.id);
    const surviving = batch(id).filter(message => ['first','last'].includes(message.content));
    assert.equal(store.expireLiveTraces(deliveries),1);
    assert.deepEqual(batch(id).map(message => message.content),['first','expire-after-fan-out','last']);
    deliveries.queueLive();
    const [a,b] = deliveries.pending();
    assert.ok(a && b);
    deliveries.update(a,{status:'accepted',taskId:'cloud-task',attempts:1});
    store.db.prepare("UPDATE traces SET createdAt='2026-07-01T00:00:00.000Z' WHERE sourceId='expire-after-fan-out'").run();
    assert.equal(store.expireLiveTraces(deliveries),1);
    assert.deepEqual(batch(id),surviving);
    assert.equal(deliveries.accepted()[0]?.taskId,'cloud-task');
    assert.equal(deliveries.ready(b)?.messages,JSON.stringify(surviving));
    deliveries.update(b,{status:'completed',attempts:1});
    assert.equal(deliveries.historyPending(scopeId,[first,last]),0);
    assert.deepEqual(store.rows('PRAGMA foreign_key_check'),[]);
});

test('mixed sending batches preserve uncertain and late success receipts and never retry a changed body', t => {
    const {store,deliveries,scopeId,append,batch,finish} = fixture(t);
    const expired = append('expired',true), kept = append('surviving');
    finish();
    const steps = () => [...deliveries.sessionHistoryBatches(scopeId,'A','session',[expired,kept])].filter(id => typeof id === 'string');
    const [id] = steps();
    assert.ok(id);
    const delivery = deliveries.nextPending()!;
    deliveries.update(delivery,{status:'sending',attempts:1});
    assert.equal(store.expireLiveTraces(deliveries),1);
    assert.deepEqual(batch(id).map(message => message.content),['surviving']);
    assert.equal(deliveries.isPending(delivery),false);
    assert.equal(store.row('SELECT acceptanceUnknown FROM batch_deliveries WHERE batchId=?',id)?.acceptanceUnknown,1);
    assert.throws(steps,/结果未确认/);
    deliveries.update(delivery,{status:'accepted',taskId:'late-receipt'});
    assert.deepEqual(steps(),[]);
    assert.equal(deliveries.accepted()[0]?.taskId,'late-receipt');
    assert.equal(deliveries.historyPending(scopeId,[expired,kept]),0);
});

test('confirmed rejection of a mixed batch can only requeue surviving messages in a new batch', t => {
    const {store,deliveries,scopeId,append,batch,finish} = fixture(t);
    const expired = append('expired',true), kept = append('surviving');
    finish();
    const steps = () => [...deliveries.sessionHistoryBatches(scopeId,'A','session',[expired,kept])].filter(id => typeof id === 'string');
    const [id] = steps();
    assert.ok(id);
    const delivery = deliveries.nextPending()!;
    deliveries.update(delivery,{status:'pending',attempts:1});
    store.expireLiveTraces(deliveries);
    assert.equal(deliveries.ready(delivery),undefined);
    const [replacement] = steps();
    assert.ok(replacement && replacement !== id);
    assert.deepEqual(batch(replacement).map(message => message.content),['surviving']);
});

test('history waiting for space drops a selected row if retention deletes it before enqueue', t => {
    const {store,deliveries,scopeId,append,batch,finish} = fixture(t);
    const expired = append('expired',true), kept = append('surviving');
    finish();
    const capacity = t.mock.method(deliveries,'canQueue',() => false);
    const steps = deliveries.sessionHistoryBatches(scopeId,'A','session',[expired,kept]);
    assert.equal(typeof steps.next().value,'number');
    store.expireLiveTraces(deliveries);
    capacity.mock.restore();
    const [id] = [...steps].filter(id => typeof id === 'string');
    assert.ok(id);
    assert.deepEqual(batch(id).map(message => message.content),['surviving']);
    store.db.prepare("UPDATE traces SET createdAt='2026-07-01T00:00:00.000Z' WHERE sourceId='surviving'").run();
    store.expireLiveTraces(deliveries);
    assert.deepEqual(batch(id),[]);
    assert.equal(deliveries.nextPending(),undefined);
    assert.equal(store.row('SELECT status FROM batch_deliveries WHERE batchId=?',id)?.status,'cancelled');
    assert.deepEqual(store.rows('PRAGMA foreign_key_check'),[]);
});

test('redacting a partial historical receipt preserves only the split projections actually sent', t => {
    const {store,deliveries,scopeId,append,batch,finish} = fixture(t);
    const expired = append('expired',true), kept = append('projected');
    const message = {role:'assistant',chat_time:'2026-12-07T00:00:00.000Z',content:[
        {type:'text',text:'kept first projection'},
        {type:'tool_use',id:'call',name:'read',input:{file:'x'}},
        {type:'text',text:'remaining '.repeat(200)},
    ]};
    store.db.prepare('UPDATE traces SET message=? WHERE sourceId=?').run(JSON.stringify(message),kept.sourceId);
    finish();
    Object.defineProperty(store,'uploadMaxTokens',{get:() => 200});
    const ids = [...deliveries.sessionHistoryBatches(scopeId,'A','session',[expired,kept])].filter(id => typeof id === 'string');
    assert.equal(ids.length,2);
    const original = ids.map(id => batch(id));
    assert.equal(original[0]![0]!.content,'expired');
    assert.ok(original[0]!.some(message => message.content === 'kept first projection'));
    assert.equal(original[1]!.length,1);
    const receipt = deliveries.nextPending()!;
    deliveries.update(receipt,{status:'completed',attempts:1});
    store.expireLiveTraces(deliveries);
    assert.deepEqual(batch(ids[0]!),original[0]!.slice(1));
    assert.deepEqual(batch(ids[1]!),original[1]);
    assert.equal(deliveries.historyPending(scopeId,[kept]),1);
    deliveries.update(deliveries.nextPending()!,{status:'completed',attempts:1});
    assert.equal(deliveries.historyPending(scopeId,[kept]),0);
});

test('retention keeps the frozen body for an identified surviving source whose evidence was corrected', t => {
    const {store,deliveries,scopeId,append,batch,finish} = fixture(t);
    const expired = append('expired',true), kept = append('stable');
    finish();
    const [id] = [...deliveries.sessionHistoryBatches(scopeId,'A','session',[expired,kept])].filter(id => typeof id === 'string');
    assert.ok(id);
    const frozen = batch(id)[1]!;
    deliveries.update(deliveries.nextPending()!,{status:'completed',attempts:1});
    store.db.prepare("UPDATE traces SET message=json_set(message,'$.content','corrected') WHERE sourceId=?").run(kept.sourceId);
    store.expireLiveTraces(deliveries);
    assert.deepEqual(batch(id),[frozen]);
    assert.equal(deliveries.historyPending(scopeId,[kept]),1);
});
