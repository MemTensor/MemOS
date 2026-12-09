import { test, type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { Store } from '../helpers/configured-service.ts';
import { Deliveries, type HistoryRecord } from '../../src/storage/deliveries.ts';

function fixture(t: TestContext) {
    const store = new Store(':memory:');
    const deliveries = new Deliveries(store);
    t.after(() => store.close());
    store.setSpaceDomains('http://fixture', 'A', ['编程']);
    const { scopeId } = store.bindProject('project', '/project', 'A', 'http://fixture', 'pi');
    store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2026-12-02T00:00:00.000Z',scopeId);
    const session = store.registerSession({agentType: 'pi', nativeSessionId: 'session', cwd: '/project'});
    const append = (key: string, text: string, time: string): HistoryRecord => {
        const turn = store.startTurn(session.id, key, false);
        store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
            .run(session.id, String(turn.id), key, '{}', JSON.stringify({role: 'user', content: text, chat_time: time}), '2099-01-01T00:00:00.000Z');
        store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(time, String(turn.id));
        return {nativeSessionId: 'session', sourceId: key};
    };
    const batch = (catalog: HistoryRecord[]) => [...deliveries.sessionHistoryBatches(scopeId, 'A', 'session', catalog)]
        .filter((id): id is string => typeof id === 'string');
    return {store, deliveries, scopeId, append, batch};
}

function firstBatch(steps: Generator<string | number>): string {
    let next = steps.next();
    while (!next.done && next.value === 0) next = steps.next();
    assert.ok(!next.done && typeof next.value === 'string', 'expected an enqueued batch');
    return next.value;
}

test('one session packs in manifest order even across turns with reversed timestamps and stored row IDs', t => {
    const {store, append, batch} = fixture(t);
    const second = append('second', '第二轮', '2026-12-01T09:00:00.000Z');
    const first = append('first', '第一轮', '2026-12-01T10:00:00.000Z');
    const [id] = batch([first, second]);
    assert.ok(id);
    const row = store.row('SELECT messages FROM batches WHERE id=?', id)!;
    assert.deepEqual(JSON.parse(String(row.messages)).map((m: {content: string; chat_time: string}) => [m.content,m.chat_time]),
        [['第一轮','2026-12-01T10:00:00.000Z'],['第二轮','2026-12-01T09:00:00.000Z']]);
    assert.deepEqual(batch([first, second]), []);
    assert.equal(store.row("SELECT COUNT(*) n FROM traces WHERE json_type(message,'$.chat_time') IS NOT NULL")!.n, 2);
});

test('due live deliveries preempt an earlier history batch and a delayed live retry does not stall history', t => {
    const {store, deliveries, append, batch} = fixture(t);
    const old = append('old', 'history', '2026-12-01T00:00:00.000Z');
    const [history] = batch([old]);
    assert.equal(deliveries.nextPending()?.batchId, history);
    const fresh = append('new', 'live', '2026-12-01T01:00:00.000Z');
    const [live] = batch([fresh]);
    assert.ok(live && history);
    store.db.prepare("UPDATE batch_deliveries SET kind='live' WHERE batchId=?").run(live);
    store.db.prepare('UPDATE batch_deliveries SET enqueuedAt=enqueuedAt-30000,nextRunAt=nextRunAt-30000 WHERE batchId=?').run(history);
    assert.equal(deliveries.nextPending()?.batchId, live);
    store.db.prepare('UPDATE batch_deliveries SET nextRunAt=? WHERE batchId=?').run(Date.now()+60_000,live);
    assert.equal(deliveries.nextPending()?.batchId, history);
});

test('resuming a partial automatic upload keeps the original order and skips only covered messages', t => {
    const {store, deliveries, scopeId, append} = fixture(t);
    const late = append('late','a '.repeat(11000), '2026-12-01T10:00:00.000Z');
    const early = append('early','b '.repeat(11000), '2026-12-01T09:00:00.000Z');
    const catalog = [late, early];
    const steps = deliveries.sessionHistoryBatches(scopeId, 'A', 'session', catalog);
    const first = firstBatch(steps);
    assert.equal(JSON.parse(String(store.row('SELECT messages FROM batches WHERE id=?', first)!.messages))[0].chat_time, '2026-12-01T10:00:00.000Z');
    const receipt = deliveries.nextPending()!;
    deliveries.update(receipt, {status:'completed',attempts:1,taskId:'server-confirmed'});
    steps.return(undefined);
    const replay = [...deliveries.sessionHistoryBatches(scopeId, 'A', 'session', catalog)].filter((id): id is string => typeof id === 'string');
    assert.equal(replay.length,1);
    assert.equal(JSON.parse(String(store.row('SELECT messages FROM batches WHERE id=?', replay[0]!)!.messages))[0].chat_time, '2026-12-01T09:00:00.000Z');
});

test('automatic generator skips newly covered work while its previous batch was in flight', t => {
    const {deliveries, scopeId, append, batch} = fixture(t);
    const a = append('a','a '.repeat(11000),'2026-12-01T00:00:00.000Z');
    const b = append('b','b '.repeat(11000),'2026-12-01T00:01:00.000Z');
    const steps = deliveries.sessionHistoryBatches(scopeId,'A','session',[a,b]);
    firstBatch(steps);
    assert.equal(batch([b]).length,1);
    assert.deepEqual([...steps].filter(id=>typeof id==='string'),[]);
});

test('an unsent automatic batch invalidated by a lower token limit leaves repacking to its manifest', t => {
    const {store, deliveries, append, batch} = fixture(t);
    const records = [append('a','甲'.repeat(250),'2026-12-01T00:00:00.000Z'),
        append('b','乙'.repeat(250),'2026-12-01T00:01:00.000Z')];
    const [id] = batch(records);
    assert.ok(id);
    store.db.exec('CREATE TABLE auto_history_jobs(batchId TEXT,cutoff TEXT)');
    store.db.prepare('INSERT INTO auto_history_jobs SELECT ?,boundAt FROM bindings WHERE spaceId=?').run(id,'A');
    Object.defineProperty(store, 'uploadMaxTokens', { get: () => 300 });
    assert.equal(deliveries.ready(deliveries.nextPending()!), undefined);
    assert.equal(store.row('SELECT status FROM batch_deliveries WHERE batchId=?',id)?.status,'cancelled');
    assert.equal(deliveries.pending().length,0);
    assert.equal(batch(records).length,2);
});

test('next-turn binding admits earlier completed history and excludes the active and creation turns across rebind', t => {
    const {store, deliveries, scopeId, append, batch} = fixture(t);
    store.unbind(scopeId,'A');
    store.bind(scopeId,'A','http://fixture','',true);
    const cutoff = Number(Date.parse(String(store.row('SELECT boundAt FROM bindings WHERE objectId=? AND spaceId=?',scopeId,'A')!.boundAt)));
    const before = new Date(cutoff-10000).toISOString(), after = new Date(cutoff+10000).toISOString();
    const old = append('old','previous completed turn',new Date(cutoff-20_000).toISOString());
    const creating = append('create','explicit creation turn',before);
    const active = append('active','turn open across binding',before);
    store.db.prepare("UPDATE turns SET completedAt=? WHERE nativeKey='active'").run(after);
    store.db.prepare(`INSERT INTO create_contexts(token,agentType,nativeSessionId,cwd,nativeTurnId,startedAt,endedAt,current,state)
        VALUES(?,?,?,?,?,?,?,0,'CREATED')`).run('create-receipt','pi','session','/project','create',before,before);
    const [id] = batch([old,creating,active]);
    assert.ok(id);
    const contents = (id: string) => JSON.parse(String(store.row('SELECT messages FROM batches WHERE id=?',id)!.messages)).map((m: {content:string})=>m.content);
    assert.deepEqual(contents(id),['previous completed turn']);
    store.db.exec('CREATE TABLE auto_history_jobs(batchId TEXT,cutoff TEXT)');
    store.db.prepare('INSERT INTO auto_history_jobs VALUES(?,?)').run(id,new Date(cutoff).toISOString());
    assert.equal(deliveries.ready(deliveries.nextPending()!)?.batchId,id);
    store.db.prepare("UPDATE turns SET completedAt=NULL WHERE nativeKey='old'").run();
    assert.equal(deliveries.ready(deliveries.nextPending()!),undefined);
    assert.equal(store.row('SELECT status FROM batch_deliveries WHERE batchId=?',id)?.status,'cancelled');
    assert.deepEqual(batch([old,creating,active]),[]);
    store.unbind(scopeId,'A');
    store.bind(scopeId,'A','http://fixture','',true);
    assert.deepEqual(batch([creating]),[]);
});

test('rebinding distinguishes uncertain attempted sends from confirmed failures and accepted receipts', t => {
    const {store, deliveries, scopeId, append, batch} = fixture(t);
    const at = '2026-12-01T12:00:00.000Z';
    const sent = append('sent','in flight at unbind',at), blocked = append('unknown','unknown acceptance',at);
    const retry = append('retry','confirmed failure',at), accepted = append('accepted','accepted on server',at);
    for (const record of [sent,blocked,retry,accepted]) {
        const [batchId] = batch([record]);
        const delivery = store.row('SELECT * FROM batch_deliveries WHERE batchId=?',batchId!)!;
        deliveries.update(delivery,{status:'sending',attempts:1});
        if (record === blocked) deliveries.update(delivery,{status:'blocked',error:'unconfirmed'});
        if (record === retry) deliveries.update(delivery,{status:'pending',error:'retryable',nextRunAt:Date.now()+1000});
        if (record === accepted) deliveries.update(delivery,{status:'accepted',taskId:'confirmed'});
    }
    store.unbind(scopeId,'A');
    store.bind(scopeId,'A','http://fixture');
    store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2026-12-02T00:00:00.000Z',scopeId);
    assert.throws(()=>batch([sent]),/上传结果未确认/);
    assert.throws(()=>batch([blocked]),/上传结果未确认/);
    assert.equal(batch([retry]).length,1);
    assert.deepEqual(batch([accepted]),[]);
    assert.equal(deliveries.queueHistory(scopeId,['A'],[sent]),true);
    assert.equal(store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE status='pending'")!.n,2);
});

test('upgrading preserves old uncertain terminal attempts while a definitive retry can continue', t => {
    const {store,scopeId,append,batch} = fixture(t);
    const at = '2026-12-01T11:00:00.000Z';
    const unknown = append('old-cancelled','legacy unconfirmed',at);
    const retry = append('old-retry','legacy confirmed failure',at);
    const [uncertainId] = batch([unknown]), [retryId] = batch([retry]);
    store.db.exec('ALTER TABLE batch_deliveries DROP COLUMN acceptanceUnknown');
    store.db.prepare("UPDATE batch_deliveries SET status='cancelled',attempts=1 WHERE batchId=?").run(uncertainId!);
    store.db.prepare("UPDATE batch_deliveries SET status='pending',attempts=1 WHERE batchId=?").run(retryId!);
    const upgraded = new Deliveries(store);
    assert.throws(()=>[...upgraded.sessionHistoryBatches(scopeId,'A','session',[unknown])],/上传结果未确认/);
    assert.equal(upgraded.nextPending()?.batchId,retryId);
    assert.equal(store.row('SELECT acceptanceUnknown FROM batch_deliveries WHERE batchId=?',retryId!)!.acceptanceUnknown,0);
});

test('a lazy catalog for a missing owner distinguishes empty selections from unmatched records', t => {
    const {deliveries, scopeId} = fixture(t);
    function* catalog() { yield {nativeSessionId:'missing',sourceId:'event'}; }
    assert.deepEqual([...deliveries.sessionHistoryBatches(scopeId,'A','missing',new Set<HistoryRecord>())],[]);
    assert.throws(()=>[...deliveries.sessionHistoryBatches(scopeId,'A','missing',catalog())],/缺少本地轨迹/);
});
