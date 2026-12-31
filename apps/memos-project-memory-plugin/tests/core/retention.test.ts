import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, readdirSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Store, PluginService, seedLegacyBatch } from '../helpers/configured-service.ts';
import { independentCalls } from '../../src/cloud/upload-capacity.ts';
import { AutomaticHistory } from '../../src/server/automatic-history.ts';
import { HistoryService } from '../../src/server/history.ts';
import { Deliveries } from '../../src/storage/deliveries.ts';

// trace-retention
{
  const local = (year: number, month: number, date: number, hour = 10) => new Date(year, month - 1, date, hour);

  test('expire the whole turn after seven full local days from its latest insertion, independent of chat time and rereads', t => {
      const dir = mkdtempSync(join(tmpdir(), 'pm-retention-')), path = join(dir, 'memory.sqlite');
      let store = new Store(path);
      t.after(() => { store.close(); rmSync(dir, {recursive:true,force:true}); });
      t.mock.timers.enable({apis:['Date'], now:local(2024, 1, 1)});
      const {scopeId} = store.bindProject('retention', dir, 'space', 'http://fixture', 'pi');
      const session = store.registerSession({agentType:'pi', nativeSessionId:'s', cwd:dir});
      const turn = store.startTurn(session.id, 'mixed');
      const capture = (id: string) => store.capture(session.id, [{sourceId:id,raw:{createdAt:new Date().toISOString()},nativeTurnId:'mixed',
          message:{role:id === 'later' ? 'assistant' : 'user', content:id, chat_time:'2010-01-01T00:00:00.000Z'}}]);
      t.mock.timers.setTime(local(2024, 2, 1, 0).getTime()-1);
      assert.equal(capture('expired'), 1);
      store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
          .run(session.id, String(turn.id), 'history', '{}', '{"role":"user","content":"history"}', local(2023, 1, 1).toISOString());
      assert.equal(capture('history'), 0, 'live reread preserves the original import');
      t.mock.timers.tick(1);
      assert.equal(capture('later'), 1);
      const deliveries = new Deliveries(store);
      assert.equal(store.expireLiveTraces(deliveries), 0);
      assert.equal(capture('history'), 0);
      t.mock.timers.setTime(local(2024, 2, 9, 0).getTime()-1);
      assert.equal(store.expireLiveTraces(deliveries), 0);
      assert.equal(store.sessionDetail(session.id,1,10,'turn').traces.length, 3);
      t.mock.timers.tick(1);
      assert.equal(store.expireLiveTraces(deliveries), 3);
      assert.deepEqual(store.sessionDetail(session.id,1,10,'turn').traces, []);
      assert.equal(capture('expired'), 0);
      assert.equal(store.expireLiveTraces(deliveries), 0);
      store.close(); store = new Store(path);
      assert.equal(capture('expired'), 0, 'a replay after restart cannot recreate it');
      assert.equal(store.isExpiredSource('pi','other','expired'), false);
      assert.equal(store.isExpiredSource('pi','s','history'), true);
      assert.deepEqual(store.binding(scopeId)?.spaceIds, ['space']);
      assert.deepEqual(store.rows('PRAGMA foreign_key_check'), []);
      assert.equal(readdirSync(dir).some(name=>name.includes('.before-')), false);
  });

  test('a large turn crosses the row budget atomically, while unrelated orphan rows age separately', t => {
      const store = new Store(':memory:'), deliveries = new Deliveries(store);
      t.after(() => store.close());
      t.mock.timers.enable({apis:['Date'], now:local(2024, 3, 18, 0)});
      const insert = store.db.prepare("INSERT INTO traces(conversationId,sourceId,raw,message,createdAt) VALUES(?,?,'{}','{}',?)");
      const old = local(2024, 3, 10, 23).toISOString(), fresh = local(2024, 3, 11, 0).toISOString();
      for (let i = 0; i < 105; i++) insert.run('large', 'trace-' + i, old);
      insert.run(null, 'old', old);
      insert.run(null, 'fresh', fresh);
      assert.equal(store.expireLiveTraces(deliveries), 105);
      assert.equal(store.row("SELECT count(*) n FROM traces WHERE conversationId='large'")?.n, 0);
      assert.equal(store.expireLiveTraces(deliveries), 1);
      assert.deepEqual(store.rows('SELECT sourceId FROM traces').map(row => row.sourceId), ['fresh']);
  });

  test('legacy orphan rows and recalls age independently of the three-month download digest', t => {
      const store = new Store(':memory:'), deliveries = new Deliveries(store);
      t.after(()=>store.close());
      const old = new Date(Date.now()-8*86400000).toISOString();
      store.db.prepare("INSERT INTO traces(sourceId,raw,message,createdAt) VALUES('orphan','{}','{}',?)").run(old);
      store.db.prepare("INSERT INTO recalls(id,kind,content,status,createdAt) VALUES('old','auto','body','ok',?),('new','auto','fresh','ok',?)")
          .run(old,new Date().toISOString());
      store.db.prepare("INSERT INTO history_downloads VALUES('pi','s','digest',1,?)").run(old);
      assert.equal(store.expireLiveTraces(deliveries),1);
      assert.deepEqual(store.rows('SELECT id FROM recalls').map(row=>row.id),['new']);
      assert.equal(store.row('SELECT COUNT(*) n FROM history_downloads')?.n,1);
      assert.equal(store.row('SELECT COUNT(*) n FROM expired_trace_sources')?.n,0);
  });

  test('a failed delete rolls back the replay marker, queue changes and trace together', t => {
      const store = new Store(':memory:');
      t.after(() => store.close());
      const deliveries = new Deliveries(store);
      store.bindProject('rollback','/rollback','space','http://fixture','pi');
      const session = store.registerSession({agentType:'pi',nativeSessionId:'rollback',cwd:'/rollback'});
      store.capture(session.id,[{sourceId:'source',nativeTurnId:'turn',raw:{timestamp:new Date().toISOString(),role:'user',content:'rollback'}}]);
      store.db.exec("UPDATE traces SET createdAt='2000-01-01T00:00:00.000Z'");
      seedLegacyBatch(store, session.id,'turn');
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
      const append = (sourceId: string, expired = false, text = sourceId, key = 'turn') => {
          const turn = store.startTurn(session.id,key);
          const message = {role:'user',content:text,chat_time:'2026-12-07T00:00:00.000Z'};
          store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,isLive) VALUES(?,?,?,?,?,?,?)')
              .run(session.id,String(turn.id),sourceId,'{}',JSON.stringify(message),expired ? '2026-07-01T00:00:00.000Z' : new Date().toISOString(),1);
          return {nativeSessionId:'session',sourceId};
      };
      const batch = (id: string) => JSON.parse(String(store.row('SELECT messages FROM batches WHERE id=?', id)!.messages)) as {id:string;content:string;chat_time:string}[];
      const finish = (key = 'turn') => seedLegacyBatch(store, session.id, key, '2026-12-07T00:00:10.000Z');
      return {store,deliveries,scopeId,append,batch,finish};
  }

  test('expired replay keeps fragment receipts on its original target and scrubs uncertain bodies', t => {
      const {store,deliveries,scopeId,append,finish,batch} = fixture(t);
      Object.defineProperty(store,'uploadMaxTokens',{value:800});
      const text = '甲乙'.repeat(900), record = append('long',true,text);
      finish();
      const saved = store.row('SELECT conversationId,message FROM traces')!;
      const replay = {...record,replay:{sourceId:record.sourceId,conversationId:String(saved.conversationId),raw:{},message:JSON.parse(String(saved.message))}};
      const queue = (space:string) => [...deliveries.sessionHistoryBatches(scopeId,space,'session',[replay])].filter(id=>typeof id==='string');
      const original = queue('A');
      assert.ok(original.length>2);
      const prefix = batch(original[0]!)[0]!.content;
      deliveries.update(deliveries.nextPending()!,{status:'accepted',taskId:'first'});
      assert.equal(store.expireLiveTraces(deliveries),0,'pending fragments still need the source');
      assert.deepEqual(queue('A'),[]);
      for (const part of deliveries.pending()) deliveries.update(part,{status:'failed',attempts:1});
      assert.equal(store.expireLiveTraces(deliveries),1);
      const rest = queue('A');
      assert.equal(rest.flatMap(id=>batch(id)).map(message=>message.content).join(''),text.slice(prefix.length));
      assert.deepEqual(queue('A'),[]);
      store.bind(scopeId,'B','http://fixture');
      const other = queue('B');
      assert.deepEqual(other,[]);
      store.unbind(scopeId,'B');
      for (const id of rest) {
          const target = store.row('SELECT * FROM batch_deliveries WHERE batchId=?',id)!;
          deliveries.update(target,{status:'sending',attempts:1});
          deliveries.update(target,{status:'blocked'});
      }
      t.mock.timers.tick(7*86400000);
      store.expireLiveTraces(deliveries);
      assert.ok(rest.every(id=>!batch(id).length));
      assert.deepEqual(queue('A'),[],'unknown receipts are still protected after scrubbing');
      assert.equal(store.row('SELECT COUNT(*) n FROM traces')?.n,0);
  });

  test('an accepted subset of independent calls still covers exactly those calls after deletion', t => {
      const {store,deliveries,scopeId,append,finish,batch} = fixture(t);
      const record = append('calls',true);
      const message = {role:'assistant',content:'intro',chat_time:'2026-12-07T00:00:00.000Z',
          tool_calls:['a','b'].map(id=>({id,function:{name:'run',arguments:'{}'}}))};
      store.db.prepare('UPDATE traces SET message=?').run(JSON.stringify(message));
      finish();
      const replay = {...record,replay:{sourceId:record.sourceId,conversationId:String(store.row('SELECT conversationId FROM traces')!.conversationId),raw:{},message}};
      const queue = () => [...deliveries.sessionHistoryBatches(scopeId,'A','session',[replay])].filter(id=>typeof id==='string');
      const [id] = queue(), pieces = independentCalls(store.batch(id!)!.messages[0]!);
      store.db.prepare('UPDATE batches SET messages=? WHERE id=?').run(JSON.stringify(pieces.slice(0,2)),id!);
      deliveries.update(deliveries.nextPending()!,{status:'accepted',taskId:'partial'});
      store.expireLiveTraces(deliveries);
      assert.deepEqual(queue().flatMap(batch),pieces.slice(2));
  });

  test('cleanup releases rejected and aged accepted receipts but preserves frozen jobs and uncertain receipts', t => {
      const {store,deliveries,scopeId,append,finish} = fixture(t);
      const saved = ['A','B','C','D'].map(space=>{
          const source=append(space,true,space,space);
          finish(space);
          const row=store.row('SELECT conversationId,message FROM traces WHERE sourceId=?',space)!;
          return {...source,replay:{sourceId:space,conversationId:String(row.conversationId),raw:{},message:JSON.parse(String(row.message))}};
      });
      store.expireLiveTraces(deliveries);
      const queue = (space:string) => {
          store.bind(scopeId,space,'http://fixture');
          const replay=saved.find(record=>record.sourceId===space)!;
          const [id] = [...deliveries.sessionHistoryBatches(scopeId,space,'session',[replay])].filter(id=>typeof id==='string');
          return store.row('SELECT * FROM batch_deliveries WHERE batchId=?',id!)!;
      };
      const failed=queue('A'), accepted=queue('B'), uncertain=queue('C'), received=queue('D');
      deliveries.update(failed,{status:'failed',attempts:1});
      deliveries.update(accepted,{status:'completed',taskId:'ok'});
      deliveries.update(received,{status:'accepted',taskId:'receipt'});
      deliveries.update(uncertain,{status:'sending',attempts:1});
      deliveries.update(uncertain,{status:'blocked'});
      const receipts = (id:unknown) => store.row('SELECT COUNT(*) n FROM history_receipts WHERE batchId=?',String(id))!.n;
      store.pruneMetadata();
      assert.equal(receipts(failed.batchId),0);
      assert.equal(receipts(accepted.batchId),1);
      const history=new HistoryService(store), automatic=new AutomaticHistory(store,history,deliveries,{});
      store.db.prepare(`INSERT INTO auto_history_jobs(scopeId,spaceId,cutoff,windowStart,turnLimit,phase)
          SELECT objectId,spaceId,boundAt,?,100,'upload' FROM bindings WHERE objectId=? AND spaceId='B'`).run('2026-12-01',scopeId);
      store.db.prepare(`INSERT INTO auto_history_jobs(scopeId,spaceId,cutoff,windowStart,turnLimit,phase,batchId)
          SELECT objectId,spaceId,boundAt,?,100,'failed',? FROM bindings WHERE objectId=? AND spaceId='A'`).run('2026-12-01',String(failed.batchId),scopeId);
      store.db.prepare("INSERT INTO auto_history_sessions SELECT id,1,? FROM auto_history_jobs")
          .run(JSON.stringify([{sessionId:'session',turnKey:'B'}]));
      t.mock.timers.tick(100*86400000);
      store.pruneMetadata();
      assert.equal(store.row('SELECT COUNT(*) n FROM auto_history_sessions')!.n,1);
      assert.equal(store.batch(String(failed.batchId)),undefined);
      assert.equal(receipts(accepted.batchId),1);
      store.db.exec("UPDATE auto_history_jobs SET phase='done'");
      store.pruneMetadata();
      assert.equal(receipts(accepted.batchId),0);
      assert.equal(store.batch(String(accepted.batchId)),undefined);
      assert.equal(receipts(uncertain.batchId),1);
      assert.equal(receipts(received.batchId),0);
      assert.equal(store.batch(String(received.batchId)),undefined);
      automatic.close(); history.close();
      // The current installation already excludes these timed messages. The old job has released its window.
      for (const record of saved) assert.equal(store.isExpiredSource('pi','session',record.sourceId),false);
      assert.deepEqual(store.rows('PRAGMA foreign_key_check'),[]);
  });

  test('early trimming skips protected uploads and does not delete arrivals after its starting snapshot', t=>{
      const {store,deliveries,append,finish,scopeId} = fixture(t);
      const saved=append('awaiting'); finish(); deliveries.queueLive();
      const [id]=[...deliveries.sessionHistoryBatches(scopeId,'A','session',[saved])].filter(id=>typeof id==='string');
      const maxId=Number(store.row('SELECT MAX(id) n FROM traces')!.n);
      append('arrived');
      const trim=(snapshot=maxId+1)=>store.expireLiveTraces(deliveries,{maxId:snapshot,limit:100,bytes:1000000});
      assert.equal(trim(),0);
      const target=store.row('SELECT * FROM batch_deliveries WHERE batchId=?',id!)!;
      deliveries.update(target,{status:'sending',attempts:1});
      assert.equal(trim(),0);
      deliveries.update(target,{status:'blocked'});
      assert.equal(trim(),0);
      deliveries.update(target,{status:'accepted',taskId:'ok'});
      assert.equal(trim(maxId),0, 'a later arrival protects the entire turn from the old snapshot');
      assert.equal(store.expireLiveTraces(deliveries,{maxId:maxId+1,limit:1,bytes:1}),2);
      assert.deepEqual(store.rows('SELECT sourceId FROM traces'),[]);
  });

  test('live snapshots retain the full turn until expiry and keep frozen receipts per Space', t => {
      const {store,deliveries,scopeId,append,batch,finish} = fixture(t);
      store.setSpaceDomains('http://fixture','B',['编程']);
      store.bind(scopeId,'B','http://fixture');
      store.db.exec("UPDATE agent_capture_periods SET startedAt='2025-01-01'; UPDATE capture_windows SET startedAt='2025-01-01'; UPDATE bindings SET boundAt='2025-01-01'");
      append('older', true);
      const first = append('first');
      append('expire-after-fan-out');
      const last = append('last');
      finish();
      const id = String(store.row('SELECT id FROM batches')!.id);
      const original = batch(id);
      assert.equal(store.expireLiveTraces(deliveries),0);
      assert.deepEqual(batch(id).map(message => message.content),['older','first','expire-after-fan-out','last']);
      deliveries.queueLive();
      const [a,b] = deliveries.pending();
      assert.ok(a && b);
      deliveries.update(a,{status:'accepted',taskId:'cloud-task',attempts:1});
      assert.equal(deliveries.ready(b)?.messages,JSON.stringify(original));
      t.mock.timers.tick(8*86400000);
      assert.equal(store.expireLiveTraces(deliveries),4);
      assert.deepEqual(batch(id),[]);
      assert.equal(deliveries.accepted()[0]?.taskId,'cloud-task');
      assert.equal(deliveries.ready(b),undefined);
      for (const space of ['A', 'B']) assert.deepEqual([...deliveries.sessionHistoryBatches(scopeId,space,'session',[first,last])],[]);
      const old = {nativeSessionId:'session',sourceId:'expire-after-fan-out',replay:{
          conversationId:String(store.row("SELECT id FROM turns WHERE nativeKey='turn'")!.id),
          sourceId:'expire-after-fan-out',raw:{},message:{role:'user',content:'expire-after-fan-out',chat_time:'2026-12-07T00:00:00.000Z'}}};
      for (const space of ['A','B']) {
          store.unbind(scopeId,space);
          store.bind(scopeId,space,'http://fixture');
          const sent = [...deliveries.sessionHistoryBatches(scopeId,space,'session',[first,old,last])]
              .filter(id=>typeof id==='string').flatMap(batch).map(m=>m.content);
          assert.deepEqual(sent,[]);
      }
      assert.deepEqual(store.rows('PRAGMA foreign_key_check'),[]);
  });

  test('mixed sending batches preserve uncertain and late success receipts and never retry a changed body', t => {
      const {store,deliveries,scopeId,append,batch,finish} = fixture(t);
      const expired = append('expired',true,undefined,'old-turn'), kept = append('surviving');
      finish('old-turn');
      finish();
      const steps = () => [...deliveries.sessionHistoryBatches(scopeId,'A','session',[expired,kept])].filter(id => typeof id === 'string');
      const [id] = steps();
      assert.ok(id);
      const delivery = deliveries.nextPending()!;
      deliveries.update(delivery,{status:'sending',attempts:1});
      assert.equal(store.expireLiveTraces(deliveries),0,'owned in-flight history keeps its original body');
      assert.deepEqual(batch(id).map(message => message.content),['expired','surviving']);
      assert.equal(deliveries.isPending(delivery),true);
      assert.equal(deliveries.ready(delivery),undefined,'in-flight body is not sent twice');
      assert.equal(store.row('SELECT acceptanceUnknown FROM batch_deliveries WHERE batchId=?',id)?.acceptanceUnknown,1);
      assert.deepEqual(steps(),[]);
      deliveries.update(delivery,{status:'accepted',taskId:'late-receipt'});
      assert.deepEqual(steps(),[]);
      assert.equal(deliveries.accepted()[0]?.taskId,'late-receipt');
  });

  test('confirmed rejection of a mixed batch can only requeue surviving messages in a new batch', t => {
      const {store,deliveries,scopeId,append,batch,finish} = fixture(t);
      const expired = append('expired',true,undefined,'old-turn'), kept = append('surviving');
      finish('old-turn');
      finish();
      const steps = () => [...deliveries.sessionHistoryBatches(scopeId,'A','session',[expired,kept])].filter(id => typeof id === 'string');
      const [id] = steps();
      assert.ok(id);
      const delivery = deliveries.nextPending()!;
      deliveries.update(delivery,{status:'failed',attempts:1});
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
      service.store.db.prepare('UPDATE agent_capture_periods SET startedAt=?').run(old);
      service.store.db.prepare('UPDATE capture_windows SET startedAt=?').run(old);
      service.store.capture(session.id, [input('old', old)]);
      seedLegacyBatch(service.store, session.id, 'old');
      const batch = service.store.batches()[0]!;
      const trace = service.store.row('SELECT id FROM traces')!;
      service.store.db.prepare('INSERT OR IGNORE INTO batch_traces VALUES(?,?)').run(batch.id, Number(trace.id));
      service.store.db.prepare('INSERT INTO auto_history_jobs(scopeId,spaceId,cutoff,windowStart,turnLimit) VALUES(?,?,?,?,?)').run(project.scopeId, 'space', old, old, 10);
      service.store.db.exec(`INSERT INTO auto_history_sessions SELECT id,1,'[]' FROM auto_history_jobs;
        INSERT INTO claude_receipts(id,event,error) VALUES('pending','{}',NULL);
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
      const nested = { sourceId: 'nested-clock', raw: {
          message: { role: 'user', content: 'host message', createdAt: nativeTime } } };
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

test('capacity pruning stops at reusable headroom and protects referenced aliases and replay markers',async t=>{
    const dir=mkdtempSync(join(tmpdir(),'pm-auto-trim-'));
    const service=new PluginService(dir,{home:dir,codexRoots:[]});
    t.after(async()=>{await service.stop();rmSync(dir,{recursive:true,force:true});});
    const {store}=service, gib=1024**3;
    store.bindProject('test',dir,'A','http://fixture','pi');
    const s=store.registerSession({agentType:'pi',nativeSessionId:'pressure',cwd:dir});
    const insert=store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)');
    const turns=[store.startTurn(s.id,'turn',false),store.startTurn(s.id,'next',false)];
    const key=(i:number)=>'long-source-'.repeat(10)+i;
    const time=new Date(Date.now()-3600000).toISOString();
    for (let i=0;i<202;i++) insert.run(s.id,turns[i<101?0:1]!.id,store.sourceKey(key(i)),'{}',JSON.stringify({role:'user',content:'body',chat_time:time}),time);
    store.db.prepare('UPDATE turns SET completedAt=? WHERE sessionId=?').run(time,s.id);
    const count=()=>Number(store.row('SELECT COUNT(*) n FROM traces')!.n);
    let threshold=false;
    t.mock.method(store,'captureCapacity',()=>({status:'ok',bytes:2*gib,availableBytes:4*gib,
        usedBytes:threshold ? Math.round(gib*count()/101) : 2*gib-1}));
    const prune=()=> (service as any).pruneTraces();
    await prune();
    assert.equal(count(),202);
    threshold=true;
    await prune();
    assert.equal(count(),101);
    assert.ok(store.isExpiredSource('pi','pressure',key(100)));
    assert.equal(store.isExpiredSource('pi','pressure',key(101)),false);
    assert.equal(store.row("SELECT COUNT(*) n FROM internal_id_values WHERE kind='source'")!.n,101);
    assert.equal(store.row('SELECT sourceId FROM traces ORDER BY id LIMIT 1')!.sourceId,key(101));
    await prune();
    assert.equal(count(),101);
    assert.deepEqual(store.rows('PRAGMA foreign_key_check'),[]);
});
