import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';
import { PluginService } from '../helpers/configured-service.ts';

const local = (year: number, month: number, date: number, hour = 10) => new Date(year, month - 1, date, hour);

test('expiry uses the strict, clamped calendar anniversary; mixed provenance, receipts and surviving rows stay intact', t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-retention-')), path = join(dir, 'memory.sqlite');
    let store = new Store(path);
    t.after(() => { store.close(); rmSync(dir, {recursive:true,force:true}); });
    t.mock.timers.enable({apis:['Date'], now:local(2024, 1, 1)});
    const {scopeId} = store.bindProject('retention', dir, 'space', 'http://fixture', 'pi');
    const session = store.registerSession({agentType:'pi', nativeSessionId:'s', cwd:dir});
    const turn = store.startTurn(session.id, 'mixed');
    const capture = (id: string) => store.capture(session.id, [{sourceId:id,raw:{createdAt:new Date().toISOString()},nativeTurnId:'mixed',
        message:{role:'user', content:id, chat_time:'2010-01-01T00:00:00.000Z'}}]);
    t.mock.timers.setTime(local(2024, 1, 31).getTime());
    assert.equal(capture('expired'), 1);
    store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
        .run(session.id, String(turn.id), 'history', '{}', '{"role":"user","content":"history"}', local(2023, 1, 1).toISOString());
    assert.equal(capture('history'), 0, 'live reread preserves the original import');
    t.mock.timers.setTime(local(2024, 2, 1).getTime());
    assert.equal(capture('later'), 1);
    const deliveries = new Deliveries(store);
    t.mock.timers.setTime(local(2024, 4, 30).getTime());
    assert.equal(store.expireLiveTraces(deliveries), 0);
    t.mock.timers.tick(1);
    assert.equal(store.expireLiveTraces(deliveries), 1);
    assert.deepEqual(store.sessionDetail(session.id,1,10,'turn').traces.map(row=>row.sourceId), ['history','later']);
    assert.equal(capture('expired'), 0);
    assert.equal(store.expireLiveTraces(deliveries), 0);
    store.close(); store = new Store(path);
    assert.equal(capture('expired'), 0, 'a replay after restart cannot recreate it');
    assert.equal(store.isExpiredSource('pi','other','expired'), false);
    assert.equal(store.row('SELECT isLive FROM traces WHERE sourceId=?','history')?.isLive, 0);
    assert.deepEqual(store.binding(scopeId)?.spaceIds, ['space']);
    assert.deepEqual(store.rows('PRAGMA foreign_key_check'), []);
    assert.equal(readdirSync(dir).some(name=>name.includes('.before-')), false);
});

test('a populated clock-format database upgrades without attributing old traces to live capture', t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-retention-upgrade-')), path = join(dir,'memory.sqlite');
    let store = new Store(path);
    t.after(() => { store.close(); rmSync(dir,{recursive:true,force:true}); });
    store.bindProject('retention',dir,'space','http://fixture','pi');
    const session = store.registerSession({agentType:'pi',nativeSessionId:'legacy',cwd:dir});
    store.capture(session.id,[{sourceId:'unknown',raw:{timestamp:new Date().toISOString(),role:'user',content:'keep'}}]);
    store.db.exec("DROP INDEX live_trace_age; ALTER TABLE traces DROP COLUMN isLive; DROP TABLE expired_trace_sources; UPDATE traces SET createdAt='2000-01-01T00:00:00.000Z'");
    store.close(); store = new Store(path);
    assert.equal(store.expireLiveTraces(new Deliveries(store)), 0);
    assert.deepEqual(store.sessionDetail(session.id).traces.map(row=>row.sourceId), ['unknown']);
});

test('startup and the existing maintenance timer clean offline while uploads are paused', async t => {
    const dir = mkdtempSync(join(tmpdir(), 'pm-retention-service-'));
    const service = new PluginService(dir,{home:dir,codexRoots:[]});
    t.after(async () => { await service.stop(); rmSync(dir,{recursive:true,force:true}); });
    service.configure({paused:true});
    t.mock.timers.enable({apis:['Date','setInterval'],now:local(2023,11,30)});
    service.store.bindProject('retention',dir,'space',service.config.value.baseUrl,'pi');
    const session = service.store.registerSession({agentType:'pi',nativeSessionId:'s',cwd:dir});
    const input = (id: string) => ({sourceId:id,raw:{timestamp:new Date().toISOString(),role:'user',content:id}});
    assert.equal(service.store.capture(session.id,Array.from({length:105}, (_, i) => input('expired-' + i))), 105);
    t.mock.timers.setTime(local(2023,12,1).getTime());
    service.store.capture(session.id,[input('second')]);
    t.mock.timers.setTime(local(2024,2,29).getTime()+1);
    service.start();
    await new Promise(resolve=>setImmediate(resolve));
    assert.deepEqual(service.store.rows('SELECT sourceId FROM traces').map(r=>r.sourceId), ['second']);
    t.mock.timers.setTime(local(2024,3,1).getTime());
    t.mock.timers.tick(60000);
    await new Promise(resolve=>setImmediate(resolve));
    assert.equal(service.store.row('SELECT count(*) AS n FROM traces')?.n, 0);
});

test('a failed delete rolls back the replay marker, queue changes and trace together', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    const deliveries = new Deliveries(store);
    store.bindProject('rollback','/rollback','space','http://fixture','pi');
    const session = store.registerSession({agentType:'pi',nativeSessionId:'rollback',cwd:'/rollback'});
    store.capture(session.id,[{sourceId:'source',nativeTurnId:'turn',raw:{timestamp:new Date().toISOString(),role:'user',content:'rollback'}}]);
    store.db.exec("UPDATE traces SET createdAt='2000-01-01T00:00:00.000Z'");
    store.finalizeTurn(session.id,'turn');
    const original = store.rows('SELECT id,messages,status FROM batches');
    assert.equal(original.length, 1);
    store.db.exec("CREATE TRIGGER fail_expiry BEFORE DELETE ON traces BEGIN SELECT RAISE(ABORT,'simulated delete failure'); END");
    assert.throws(() => store.expireLiveTraces(deliveries), /simulated delete failure/);
    assert.equal(store.isExpiredSource('pi','rollback','source'), false);
    assert.equal(store.row('SELECT COUNT(*) AS n FROM traces')?.n, 1);
    assert.deepEqual(store.rows('SELECT id,messages,status FROM batches'), original);
    store.db.exec('DROP TRIGGER fail_expiry');
    assert.equal(store.expireLiveTraces(deliveries), 1);
    assert.equal(store.isExpiredSource('pi','rollback','source'), true);
    assert.equal(store.sessionDetail(session.id,1,10,'turn').total, 0);
});

test('WorkBuddy retention matches the other final-answer representation without hiding an independent native message', t => {
    const store = new Store(':memory:');
    t.after(() => store.close());
    store.bindProject('workbuddy','/project','space','http://fixture','workbuddy');
    const session = store.registerSession({agentType:'workbuddy',nativeSessionId:'s',cwd:'/project'});
    const turn = store.startTurn(session.id,'t');
    const message = {role:'assistant',content:'same answer'};
    const raw = {type:'message',status:'completed',id:'a'};
    store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,isLive) VALUES(?,?,?,?,?,?,1)')
        .run(session.id,String(turn.id),'native-a',JSON.stringify(raw),JSON.stringify(message),'2000-01-01T00:00:00.000Z');
    assert.equal(store.expireLiveTraces(new Deliveries(store)), 1);
    assert.equal(store.isExpiredRecord('workbuddy','s',{sourceId:'stop', nativeTurnId:'t',raw:{hook_event_name:'Stop'},message}),true);
    assert.equal(store.isExpiredRecord('workbuddy','s',{sourceId:'native-b',nativeTurnId:'t',raw:{...raw,id:'b'},message}),false);
});
