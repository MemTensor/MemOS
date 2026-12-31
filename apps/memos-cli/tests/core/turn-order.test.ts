import test from 'node:test';
import assert from 'node:assert/strict';
import { Store } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { HistoryService } from '../../src/server/history.ts';
import { orderTurnTraces } from '../../src/storage/trace-order.ts';
import type { Message } from '../../src/adapters/types.ts';

function fixture(t: test.TestContext) {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const deliveries = new Deliveries(store);
    const { scopeId } = store.bindProject('project', '/project', 'A', 'http://fixture', 'qwen-code');
    const session = store.registerSession({agentType:'qwen-code', nativeSessionId:'host', cwd:'/project'});
    const start = Date.now();
    const at = (offset: number) => new Date(start + offset).toISOString();
    const add = (id: string, offset?: number, fields: Partial<Message> = {}, key = 'first') => {
        const message = { role:'assistant', content:id, ...fields, ...(offset === undefined ? {} : {chat_time:at(offset)}) };
        store.capture(session.id, [{sourceId:id, nativeTurnId:key, message, raw:{message}}]);
    };
    store.startTurn(session.id,'first');
    const groups = () => store.viewerSessionDetail(session.id,1,10).groups.map(group =>
        group.traces.map(row => (row.message as Message).content));
    return {store, deliveries, session, scopeId, at, add, groups};
}

test('late tool traces and prompt share one order in Viewer, live delivery and local history', async t => {
    const {store, deliveries, session, scopeId, at, add, groups} = fixture(t);
    add('answer', 5);
    add('result', 4, {role:'tool',tool_call_id:'x'});
    add('question', 1, {role:'user'});
    add('call', 3, {tool_calls:[{type:'function',id:'x',function:{name:'read',arguments:'{}'}}]});
    add('intro', 2);
    store.finalizeTurn(session.id,'first',at(6));
    const expected = ['question','intro','call','result','answer'];
    assert.deepEqual(groups(),[expected]);
    const page = store.sessionDetail(session.id,1,1,'turn');
    assert.deepEqual(page.traces.map(row => (row.message as Message).content),expected);
    assert.deepEqual(store.sessionDetail(session.id,1,2,'trace').traces.map(row => (row.message as Message).content),['answer','result']);
    assert.deepEqual(store.batches()[0]!.messages.map(m=>m.content),expected);
    deliveries.queueLive();
    assert.deepEqual(store.batches().map(b=>b.messages.map(m=>m.content)),[expected]);
    const history = new HistoryService(store,{home:store.home});
    const selected = await history.selectTurns(scopeId,at(0),at(7),10);
    const {records} = await history.materializeSelected(scopeId,selected.turns,at(7));
    assert.deepEqual(records.map(record=>record.sourceId),expected);
    store.bind(scopeId,'B','http://fixture');
    store.db.prepare('UPDATE bindings SET boundAt=? WHERE spaceId=?').run(at(8),'B');
    assert.deepEqual([...deliveries.sessionHistoryBatches(scopeId,'B','host',records)],[]);
    assert.deepEqual(store.rows('SELECT message FROM traces ORDER BY id').map(row=>JSON.parse(String(row.message)).content),
        ['answer','result','question','call','intro']);
});

test('untimed entries separate stable runs and interleaved turns retain their page order', t => {
    const {store,session,add,groups} = fixture(t);
    add('later',5);
    add('other answer',2,{},'second');
    add('early',3);
    add('same',3);
    add('unknown');
    add('other question',1,{role:'user'},'second');
    add('after',2);
    add('before',1);
    add('prompt',undefined,{role:'user'});
    assert.deepEqual(groups(),[['prompt','early','same','later','unknown','before','after'],['other question','other answer']]);
    assert.equal(store.viewerSessionDetail(session.id,2,1).groups[0]?.traces.length,2);
});

test('parallel tool calls keep causal order even when clocks disagree', t => {
    const {add,groups} = fixture(t);
    add('prompt',0,{role:'user'});
    add('A',6,{tool_calls:[{id:'a',type:'function',function:{name:'A',arguments:'{}'}}]});
    add('B',2,{content:[{type:'tool_use',id:'b',name:'B',input:{}}]});
    add('result A',4,{role:'tool',tool_call_id:'a'});
    add('result B',1,{role:'tool',tool_call_id:'b'});
    add('answer',7);
    assert.deepEqual(groups(),[['prompt',[{type:'tool_use',id:'b',name:'B',input:{}}],'result B','A','result A','answer']]);
});

test('late live evidence is ordered separately without changing the accepted payload', t => {
    const {store,session,deliveries,at,add} = fixture(t);
    add('prompt',1,{role:'user'});
    add('answer',5);
    store.finalizeTurn(session.id,'first',at(6));
    deliveries.queueLive();
    const [delivery] = deliveries.pending();
    assert.ok(delivery);
    deliveries.update(delivery,{status:'accepted',attempts:1,taskId:'accepted'});
    const original = store.batches()[0]!;
    add('late second',4);
    add('late first',2);
    deliveries.queueLive();
    assert.deepEqual(store.batch(original.id)?.messages,original.messages);
    assert.deepEqual(store.batches().filter(batch=>batch.id!==original.id).map(batch=>batch.messages.map(m=>m.content)),
        [['late first','late second']]);
});

test('native positions, message parts and parent links outrank conflicting clocks', () => {
    const late = {role:'assistant',content:'first',chat_time:'2026-12-17T12:39:30Z'};
    const early = {role:'assistant',content:'second',chat_time:'2026-12-17T12:39:28Z'};
    for (const [first,second] of [
        [{id:'a'},{id:'b',parentId:'a'}],
        [{id:'same'},{id:'same'}],
        [{seq:4},{seq:5}],
        [{sourceOrdinal:1,sourcePart:0},{sourceOrdinal:1,sourcePart:1}],
    ]) {
        const rows = [{message:late,raw:first},{message:early,raw:JSON.stringify(second)}];
        assert.deepEqual(orderTurnTraces(rows),rows);
    }
    const codex = [{message:late,canonicalSourceId:'a'},{message:early,canonicalSourceId:'b'}];
    assert.deepEqual(orderTurnTraces(codex),codex);
    const invalid = [{message:late},{message:{...early,chat_time:'unknown'}},{message:early}];
    assert.deepEqual(orderTurnTraces(invalid),invalid);
});

test('only the opening user moves, missing clocks stay absent and a second prompt separates runs', () => {
    const rows = ['assistant','tool','user','assistant','user','assistant'].map((role,index) => ({
        message:{role,content:String(index)}
    }));
    assert.deepEqual(orderTurnTraces(rows),[rows[2],rows[0],rows[1],rows[3],rows[4],rows[5]]);
    assert.ok(rows.every(row=>!('chat_time' in row.message)));
    assert.deepEqual(orderTurnTraces(rows.slice(0,2)),rows.slice(0,2));
});

test('a conflicting dependency cycle preserves the original run', () => {
    const rows = ['a','b'].map((id,i) => ({
        raw:{id,parentId:i===0?'b':'a'},
        message:{role:'assistant',content:id,chat_time:new Date(2000-i).toISOString()}
    }));
    assert.deepEqual(orderTurnTraces(rows),rows);
});

test('late candidates collapse repeated evidence without changing delivery eligibility', t => {
    const {store,session,deliveries,at,add} = fixture(t);
    for (const turn of ['first','second']) {
        add(turn+' prompt',1,{role:'user'},turn);
        add(turn+' answer',5,{},turn);
        store.finalizeTurn(session.id,turn,at(6));
    }
    deliveries.queueLive();
    for (const delivery of deliveries.pending()) deliveries.update(delivery,{status:'accepted',attempts:1,taskId:'ok-'+delivery.batchId});
    const originals = store.batches();
    assert.equal(originals.length,2);
    const ids = () => [...store.lateCandidates()].map(b=>b.id).sort();
    assert.deepEqual(ids(),[]);
    for (let i=0;i<80;i++) add('unbatched '+i,3,{},'running');
    assert.deepEqual(ids(),[]);
    for (const turn of ['first','second']) for (let i=0;i<3;i++) add(turn+' late '+i,3,{},turn);
    assert.deepEqual(ids(),originals.map(b=>b.id).sort());
    deliveries.queueLive();
    assert.deepEqual(ids(),[]);
    assert.deepEqual(store.batches().filter(b=>!originals.some(o=>o.id===b.id)).map(b=>b.messages.length),[3,3]);
    deliveries.queueLive();
    assert.equal(store.batches().length,4);
});
