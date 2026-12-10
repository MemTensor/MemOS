import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store, PluginService } from '../helpers/configured-service.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';

// trace-retention
{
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
}

// trace-retention-deliveries
{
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
}

// trace-time-upgrade
{
  test('the clock upgrade discards old traces and queue state once, without rebinding or replaying', async t => {
      const dir = mkdtempSync(join(tmpdir(), 'memos-clock-upgrade-'));
      const open = () => new PluginService(dir, { home: dir, codexRoots: [] });
      let service = open();
      t.after(async () => { await service.stop(); rmSync(dir, { recursive: true, force: true }); });
      const project = service.store.bindProject('clock', dir, 'space', service.config.value.baseUrl, 'cline-cli');
      const session = service.store.registerSession({ agentType: 'cline-cli', cwd: dir, nativeSessionId: 'clock-session' });
      const old = '2020-04-02T03:04:05.000Z';
      const input = (sourceId: string, timestamp: string) => ({ sourceId, nativeTurnId: sourceId, raw: { role: 'user', content: sourceId, timestamp } });
      service.store.db.prepare('UPDATE capture_windows SET startedAt=?').run(old);
      service.store.capture(session.id, [input('old', old)]);
      service.store.finalizeTurn(session.id, 'old');
      const batch = service.store.batches()[0]!;
      const trace = service.store.row('SELECT id FROM traces')!;
      service.store.db.prepare('INSERT OR IGNORE INTO batch_traces VALUES(?,?)').run(batch.id, Number(trace.id));
      service.store.db.prepare('INSERT INTO auto_history_jobs(scopeId,spaceId,cutoff,windowStart,turnLimit) VALUES(?,?,?,?,?)').run(project.scopeId, 'space', old, old, 10);
      service.store.db.exec(`INSERT INTO auto_history_sessions SELECT id,1,'[]' FROM auto_history_jobs;
        INSERT INTO claude_receipts VALUES('pending','{}',NULL);
        ALTER TABLE codex_event_meta ADD COLUMN legacyTime TEXT;
        ALTER TABLE cloud_diagnostics RENAME COLUMN lastSeenAt TO legacyTime;
        PRAGMA user_version=4`);
      const before = service.store.row('SELECT * FROM bindings WHERE objectId=?', project.scopeId);
      await service.stop();
      service = open();
      for (const table of ['traces','turns','batches','batch_traces','batch_deliveries','auto_history_jobs','auto_history_sessions','claude_receipts'])
          assert.equal(service.store.row(`SELECT count(*) AS n FROM ${table}`)!.n, 0, table);
      assert.deepEqual(service.store.row('SELECT * FROM bindings WHERE objectId=?', project.scopeId), before);
      assert.deepEqual(service.store.rows('PRAGMA foreign_key_check'), []);
      assert.equal(service.store.rows('PRAGMA table_info(codex_event_meta)').some(row => row.name === 'legacyTime'), false);
      assert.ok(service.store.rows('PRAGMA table_info(cloud_diagnostics)').some(row => row.name === 'lastSeenAt'));
      assert.equal(readdirSync(dir).some(name => name.includes('.before-')), false);
      assert.equal(service.store.capture(session.id, [input('old', old)]), 0);
      assert.equal(service.store.capture(session.id, [input('fresh', new Date().toISOString())]), 1);
      const fresh = service.store.row('SELECT id,createdAt,message FROM traces');
      const nativeTime = new Date().toISOString();
      const nested = { sourceId: 'nested-clock', raw: { type: 'response_item',
          payload: { type: 'message', role: 'user', content: 'host message', createdAt: nativeTime } } };
      assert.equal(service.store.capture(session.id, [nested]), 1);
      assert.equal(service.store.row("SELECT json_extract(message,'$.chat_time') AS time FROM traces WHERE sourceId='nested-clock'")!.time, nativeTime);
      const receiptOnly = { sourceId: 'no-source-time', raw: { createdAt: new Date().toISOString() }, message: { role: 'user', content: 'no clock' } };
      assert.equal(service.store.capture(session.id, [receiptOnly]), 1);
      const captured = service.store.row("SELECT createdAt,message,raw FROM traces WHERE sourceId='no-source-time'")!;
      assert.ok(Number.isFinite(Date.parse(String(captured.createdAt))));
      assert.equal(Object.hasOwn(JSON.parse(String(captured.message)), 'chat_time'), false);
      assert.equal(Object.hasOwn(JSON.parse(String(captured.raw)), 'createdAt'), false);
      assert.equal(service.store.capture(session.id, [receiptOnly]), 0);
      assert.deepEqual(service.store.row("SELECT createdAt,message,raw FROM traces WHERE sourceId='no-source-time'"), captured);
      const enabled = service.store.memory.get(project.scopeId)!.enabledAt;
      await service.stop();
      service = open();
      assert.deepEqual(service.store.row("SELECT id,createdAt,message FROM traces WHERE sourceId='fresh'"), fresh);
      assert.equal(service.store.memory.get(project.scopeId)!.enabledAt, enabled);
      assert.equal(service.store.row('SELECT count(*) AS n FROM auto_history_jobs')!.n, 0);
  });
}
