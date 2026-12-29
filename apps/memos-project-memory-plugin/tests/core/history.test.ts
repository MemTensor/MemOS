import test, { type TestContext } from 'node:test';
import assert from 'node:assert/strict';
import { accountSpaces, codexProject, Store, PluginService } from '../helpers/configured-service.ts';
import { Deliveries, type HistoryRecord } from '../../src/storage/deliveries.ts';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { HistoryService } from '../../src/server/history.ts';
import { parseCodexRollout } from '../../src/adapters/codex-cli/rollout.ts';
import { createServer, type Server } from 'node:http';
import { createLocalServer } from '../../src/server/http.ts';
import { countUploadText } from '../../src/cloud/upload-capacity.ts';
import { captureUploads } from '../helpers/capture-uploads.ts';

// auto-history-batches
{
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

  for (const kind of ['live', 'history']) test(`Space receipts deduplicate ${kind} messages across rebinds without suppressing a different Space`, t => {
      const {store, deliveries, scopeId, append, batch} = fixture(t);
      const first = Array.from({length: 10}, (_, i) => append('old-' + i, 'old ' + i, '2026-12-01T09:00:00.000Z'));
      const [accepted] = batch(first);
      store.db.prepare('UPDATE batch_deliveries SET kind=? WHERE batchId=?').run(kind, accepted!);
      deliveries.update(store.row('SELECT * FROM batch_deliveries WHERE batchId=?', accepted!)!, {status:'accepted', taskId:'confirmed'});
      const frozen = store.row('SELECT messages FROM batches WHERE id=?', accepted!)!.messages;
      store.unbind(scopeId, 'A'); store.bind(scopeId, 'A', 'http://fixture');
      store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=?').run('2026-12-02T00:00:00.000Z', scopeId);
      const next = Array.from({length: 5}, (_, i) => append('new-' + i, 'new ' + i, '2026-12-01T10:00:00.000Z'));
      const catalog = [...first, ...next], [remaining] = batch(catalog);
      assert.deepEqual(JSON.parse(String(store.row('SELECT messages FROM batches WHERE id=?', remaining!)!.messages)).map((m: {content:string}) => m.content), next.map((_, i) => 'new ' + i));
      assert.deepEqual(batch(catalog), [], 'pending receipts also prevent duplicate queueing');
      store.bind(scopeId, 'B', 'http://fixture');
      store.db.prepare('UPDATE bindings SET boundAt=? WHERE objectId=? AND spaceId=?').run('2026-12-02T00:00:00.000Z', scopeId, 'B');
      const [other] = [...deliveries.sessionHistoryBatches(scopeId, 'B', 'session', catalog)].filter((id): id is string => typeof id === 'string');
      assert.equal(JSON.parse(String(store.row('SELECT messages FROM batches WHERE id=?', other!)!.messages)).length, 15);
      assert.equal(store.row('SELECT messages FROM batches WHERE id=?', accepted!)!.messages, frozen);
      assert.equal(store.row('SELECT count(*) n FROM traces')!.n, 15);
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
      assert.throws(()=>batch([sent]),/上传结果待核对/);
      assert.throws(()=>batch([blocked]),/上传结果待核对/);
      assert.equal(batch([retry]).length,1);
      assert.deepEqual(batch([accepted]),[]);
      assert.equal(store.row("SELECT COUNT(*) n FROM batch_deliveries WHERE status='pending'")!.n,1);
  });
}

// auto-history-selection
{
  test('select the newest complete turns globally, then group by original session and source order; reread only frozen turns', async t => {
      const home = await mkdtemp(join(tmpdir(), 'pm-history-select-')), root = '/project';
      const directory = join(home, '.pi/agent/sessions', 'project');
      await mkdir(directory, {recursive:true});
      const store = new Store(':memory:'), history = new HistoryService(store, {home});
      t.after(async () => { history.close(); store.close(); await rm(home,{recursive:true,force:true}); });
      const {scopeId} = store.bindProject('P',root,'space','http://fixture','pi');
      const day = '2026-12-01T';
      const make = (id: string, turns: [string,string,string][]) => [
          {id, type:'session', cwd:root, timestamp:day+(id === 'A'?'06':'07')+':00:00Z'},
          ...turns.flatMap(([key,start,end])=>[
              {type:'message',id:key, timestamp:day+start+'Z', message:{role:'user',content:key}},
              {type:'message',id:key+'-answer', timestamp:day+end+'Z', message:{role:'assistant',content:key,stopReason:'stop'}}]),
      ].map(row=>JSON.stringify(row)).join('\n');
      const turnsA: [string,string,string][] = [['old','00:01:00','00:02:00'], ['one','09:00:00','12:00:00'], ['two','10:50:00','10:51:00']];
      const file = join(directory,'A.jsonl');
      await writeFile(file,make('A',turnsA));
      await writeFile(join(directory,'B.jsonl'),make('B',[['three','10:00:00','10:20:00']]));
      const cutoff=day+'15:00:00.000Z';
      const selected=await history.selectTurns(scopeId,day+'00:00:00.000Z',cutoff,3);
      assert.deepEqual(selected.turns.map(turn=>[turn.sessionId,turn.turnKey]),[['A','one'],['A','two'],['B','three']]);
      assert.equal(selected.skipped,0);
      assert.equal(store.row('SELECT COUNT(*) n FROM traces')!.n,0);
      await writeFile(file,make('A',[...turnsA,['late','13:00:00','13:30:00']]));
      const restarted=new HistoryService(store,{home});
      const collectedAt = '2027-01-15T08:00:00.000Z';
      t.mock.timers.enable({apis:['Date'], now: Date.parse(collectedAt)});
      const batch=await restarted.materializeSelected(scopeId,JSON.parse(JSON.stringify(selected.turns.slice(0,2))),cutoff);
      assert.deepEqual(batch.records.map(r=>r.sourceId),['entry:one','entry:one-answer','entry:two','entry:two-answer']);
      assert.ok(batch.records.every(record => Object.keys(record).length === 2));
      const clocks = () => store.rows("SELECT createdAt, json_extract(message,'$.chat_time') AS chat_time FROM traces ORDER BY id")
          .map(row => [row.createdAt,row.chat_time]);
      const expectedClocks = ['09:00','12:00','10:50','10:51'].map(time => [collectedAt, day+time+':00.000Z']);
      assert.deepEqual(clocks(),expectedClocks);
      t.mock.timers.tick(60_000);
      await restarted.materializeSelected(scopeId,selected.turns.slice(0,2),cutoff);
      assert.deepEqual(clocks(),expectedClocks);
      store.db.prepare("UPDATE traces SET message=json_set(message,'$.chat_time',?) WHERE sourceId='entry:one'").run(cutoff);
      const conflict = await restarted.materializeSelected(scopeId,selected.turns.slice(0,2),cutoff);
      assert.equal(conflict.skipped,1);
      assert.deepEqual(conflict.records.map(record=>record.sourceId),['entry:two','entry:two-answer']);
      const changed=make('A',turnsA).replace('"content":"one"', '"content":"rewritten"');
      await writeFile(file,changed);
      assert.equal((await restarted.materializeSelected(scopeId,selected.turns.slice(0,2),cutoff)).skipped,1);
      restarted.close();
  });

  test('Codex live and history keep the same task records across background child turns', async t => {
      const home = await mkdtemp(join(tmpdir(),'pm-history-allowlist-'));
      const store = new Store(':memory:'), history = new HistoryService(store,{codexRoots:[home]});
      t.after(async()=>{history.close();store.close();await rm(home,{recursive:true,force:true});});
      const root='/project', native=codexProject(store,root,['parent'],'P');
      const {scopeId}=store.bindProject('P',root,'space','http://fixture','codex-cli','',false,native);
      const stamp=(n:number)=>new Date(Date.UTC(2026,0,1,0,0,n)).toISOString();
      const row=(type:string,payload:object,n:number)=>JSON.stringify({type,payload,ordinal:n,timestamp:stamp(n)})+'\n';
      const msg=(role:string,content:string,n:number)=>row('response_item',{type:'message',id:content,role,content},n);
      const start=(turn_id:string,n:number,extra={})=>row('event_msg',{type:'task_started',turn_id,root_turn_id:'root',...extra},n);
      const end=(turn_id:string,n:number)=>row('event_msg',{type:'task_complete',turn_id},n);
      const parent=row('session_meta',{id:'parent',cwd:root,source:'cli'},0)+start('root',1)
          +msg('user','ask',2)+msg('assistant','answer',8)+end('root',9);
      const child=row('session_meta',{id:'child',cwd:root,parent_thread_id:'parent',source:{subagent:{thread_spawn:{parent_thread_id:'parent'}}}},0)
          +start('worker',1)+msg('user','work',3)+msg('assistant','result',4)+end('worker',5)
          +start('audit',6)+row('turn_context',{turn_id:'audit',model:'codex-auto-review'},7)
          +msg('user','private-review',8)+msg('assistant','private-result',9)+end('audit',10);
      const files=[parent,child].map((_,i)=>join(home,'rollout-'+i+'.jsonl'));
      await Promise.all([parent,child].map((body,i)=>writeFile(files[i]!,body)));
      const select=()=>history.selectTurns(scopeId,stamp(0),stamp(15),10);
      const selected=await select();
      assert.deepEqual(selected.turns.map(t=>t.completedAt),[stamp(9)]);
      const backfill=await history.materializeSelected(scopeId,selected.turns,stamp(15));
      assert.equal(backfill.skipped,0);
      assert.equal(backfill.records.length,4);
      assert.deepEqual(backfill.records.map(r=>r.nativeSessionId),['parent','child','child','parent']);
      const live=parseCodexRollout(child+start('hint',11,{purpose:'prompt_suggestion'})
          +msg('user','hint',12)+row('event_msg',{type:'unknown_payload'},13),files[1]);
      await writeFile(files[1]!,child+start('hint',11,{purpose:'prompt_suggestion'})
          +msg('user','hint',12)+row('event_msg',{type:'unknown_payload'},13));
      assert.deepEqual((await select()).turns.map(t=>t.digest),selected.turns.map(t=>t.digest));
      store.applyCodexSnapshots([parseCodexRollout(parent,files[0]),live],{prepareUploads:false,requireBinding:true});
      assert.deepEqual(store.rows("SELECT json_extract(message,'$.content') AS text FROM traces ORDER BY json_extract(message,'$.chat_time')").map(r=>r.text),
          ['ask','work','result','answer']);
      assert.equal(store.row('SELECT captureStatus FROM codex_rounds')?.captureStatus,'complete');
  });

  test('Codex subagent messages stay in the selected owner turn and preserve their original sender and time', async t => {
      const home = await mkdtemp(join(tmpdir(),'pm-auto-history-codex-')), root='/project';
      const store = new Store(':memory:'), history = new HistoryService(store,{codexRoots:[home]});
      t.after(async()=>{history.close();store.close();await rm(home,{recursive:true,force:true});});
      const native = codexProject(store, root, ['parent'], 'P');
      const {scopeId} = store.bindProject('P',root,'space','http://fixture','codex-cli','',false,native);
      const stamp=(n:number)=>'2026-12-01T00:00:'+String(n).padStart(2,'0')+'.000Z';
      const row=(type:string,payload:object,n:number)=>JSON.stringify({type,payload,ordinal:n,timestamp:stamp(n)})+'\n';
      const msg=(role:string,text:string,n:number)=>row('response_item',{type:'message',id:text,role,content:text},n);
      const task=(type:string,turn_id:string,n:number,extra={})=>row('event_msg',{type,turn_id,...extra},n);
      await writeFile(join(home,'rollout-parent.jsonl'),row('session_meta',{id:'parent',cwd:root,source:'cli'},0)
          +task('task_started','R',1)+msg('user','delegate',2)
          +row('response_item',{type:'function_call',id:'spawn',call_id:'spawn',name:'collaboration.spawn_agent',arguments:'{"task_name":"worker"}'},3)
          +row('response_item',{type:'function_call_output',id:'result',call_id:'spawn',output:'{"agent_id":"child","task_name":"/root/worker"}'},4)
          +msg('assistant','done',8)+task('task_complete','R',9));
      await writeFile(join(home,'rollout-child.jsonl'),row('session_meta',{id:'child',cwd:'/worktree',source:{subagent:{thread_spawn:{parent_thread_id:'parent'}}},
          parent_thread_id:'parent',agent_path:'/root/worker',subagent_history_start_ordinal:1},0)
          +task('task_started','C',1,{root_turn_id:'R',turn_attribution:{parent_turn_id:'R',root_turn_id:'R'}})
          +msg('user','task',5)+msg('assistant','result',6)+task('task_complete','C',7));
      const live = parseCodexRollout(row('session_meta',{id:'parent',cwd:root,source:'cli'},10)
          +task('task_started','live',11)+msg('user','current',12),'live-source');
      store.applyCodexSnapshots([live],{prepareUploads:false,requireBinding:true});
      const liveTurn = store.row("SELECT id FROM turns WHERE nativeKey='live'")!.id;
      store.db.exec(`CREATE TRIGGER protect_live BEFORE UPDATE ON traces
        WHEN OLD.conversationId=(SELECT id FROM turns WHERE nativeKey='live') BEGIN SELECT RAISE(ABORT,'历史任务重写实时轨迹'); END;`);
      const selected=await history.selectTurns(scopeId,stamp(0),stamp(10),1);
      assert.deepEqual(selected.turns.map(item=>[item.sessionId,item.turnKey]),[['parent','R']]);
      const result=await history.materializeSelected(scopeId,selected.turns,stamp(10));
      assert.equal(result.skipped,0);
      assert.equal(store.row("SELECT currentTurnId FROM sessions WHERE nativeSessionId='parent'")?.currentTurnId,liveTurn);
      assert.equal(store.row("SELECT captureStatus FROM codex_rounds WHERE rootTurnId='live'")?.captureStatus,'collecting');
      assert.deepEqual(result.records.map(record=>[record.nativeSessionId,store.row("SELECT json_extract(message,'$.chat_time') AS time FROM traces WHERE sourceId=?",record.sourceId)?.time]),[
          ['parent',stamp(2)],['parent',stamp(3)],['parent',stamp(4)],['child',stamp(5)],['child',stamp(6)],['parent',stamp(8)]]);
      assert.ok(result.records.every(record => store.row('SELECT isLive FROM traces WHERE sourceId=?',record.sourceId)?.isLive === 0));
      t.mock.timers.enable({apis:['Date'],now:Date.now()});
      const expired = result.records[0]!;
      store.db.prepare('UPDATE traces SET createdAt=?,isLive=1 WHERE sourceId=?').run('2025-01-01T00:00:00.000Z',expired.sourceId);
      const deliveries = new Deliveries(store);
      assert.equal(store.expireLiveTraces(deliveries),0, 'newer records protect the entire parent and child turn');
      store.db.prepare("UPDATE traces SET createdAt='2025-01-01T00:00:00.000Z' WHERE conversationId<>?").run(String(liveTurn));
      assert.equal(store.expireLiveTraces(deliveries),result.records.length);
      const retained = await history.materializeSelected(scopeId,selected.turns,stamp(10));
      assert.deepEqual(retained,{records:[],skipped:1});
      assert.equal(store.row('SELECT COUNT(*) n FROM traces WHERE conversationId=?',String(liveTurn))?.n,1);
      assert.equal(store.row('SELECT id FROM traces WHERE sourceId=?',expired.sourceId),undefined);
      const replay = await history.materializeSelected(scopeId,selected.turns,stamp(10),undefined,undefined,true);
      assert.deepEqual(replay.records.map(record=>record.sourceId),result.records.map(record=>record.sourceId));
      assert.equal(replay.records[0]?.replay?.message?.chat_time,stamp(2));
      assert.equal(store.row('SELECT id FROM traces WHERE sourceId=?',expired.sourceId),undefined);

  });

  test('WorkBuddy reuses a native receipt after trace expiry for the same destination', async t => {
      const home = await mkdtemp(join(tmpdir(),'pm-history-workbuddy-')), directory = join(home,'.workbuddy/projects/test');
      await mkdir(directory,{recursive:true});
      const store = new Store(':memory:'), history = new HistoryService(store,{home}), deliveries = new Deliveries(store);
      t.after(async () => { history.close(); store.close(); await rm(home,{recursive:true,force:true}); });
      const time = '2025-01-05T10:00:00.000Z', cwd = '/project', sessionId = 's', generation_id = 't';
      const {scopeId} = store.bindProject('P',cwd,'S','http://fixture','workbuddy');
      const session = store.registerSession({agentType:'workbuddy',nativeSessionId:sessionId,cwd});
      const turn = store.startTurn(session.id,generation_id);
      store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt,isLive) VALUES(?,?,?,?,?,?,1)')
          .run(session.id,String(turn.id),'workbuddy:s:message:a','{"type":"message","id":"a","status":"completed","workBuddyEnd":"final"}',
              JSON.stringify({role:'assistant',id:'a',content:'expired reply',chat_time:time}),time);
      await writeFile(join(directory,'source.jsonl'),[
          {id:sessionId,sessionId,cwd},
          {id:'q',type:'message',role:'user',sessionId,generation_id,timestamp:time,content:'prompt',providerData:{startsNewUserRequest:true,conversationRequestId:generation_id}},
          {id:'a',type:'message',role:'assistant',sessionId,generation_id,timestamp:time,status:'completed',content:'expired reply',providerData:{conversationRequestId:generation_id}},
          {type:'acp-terminal-state',requestId:generation_id,parentId:'a',stopReason:'end_turn',timestamp:time},
      ].map(row=>JSON.stringify(row)).join('\n'));
      t.mock.timers.enable({apis:['Date'],now:Date.parse('2025-05-01T00:00:00.000Z')});
      store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(time,turn.id);
      const queue = (space:string, records:HistoryRecord[]) => [...deliveries.sessionHistoryBatches(scopeId,space,sessionId,records,true)]
          .filter(id=>typeof id==='string').flatMap(id=>store.batch(id)!.messages.map(message=>message.content));
      assert.deepEqual(queue('S',[{nativeSessionId:sessionId,sourceId:'workbuddy:s:message:a'}]),['expired reply']);
      deliveries.update(deliveries.nextPending()!,{status:'accepted',taskId:'native'});
      const selected = await history.selectTurns(scopeId,time,time,1);
      assert.equal(selected.turns.length,1);
      assert.equal(store.expireLiveTraces(deliveries),1);
      const result = await history.materializeSelected(scopeId,selected.turns,time);
      assert.deepEqual(result,{records:[{nativeSessionId:'s',sourceId:'workbuddy:s:message:q'}],skipped:0});
      const replay = await history.materializeSelected(scopeId,selected.turns,time,undefined,undefined,true);
      assert.deepEqual(queue('S',replay.records),['prompt']);
      store.bind(scopeId,'other','http://fixture');
      assert.deepEqual(queue('other',replay.records),['prompt','expired reply']);
      assert.deepEqual(store.rows('SELECT sourceId FROM traces').map(row=>row.sourceId),['workbuddy:s:message:q']);
  });

  test('local-only turns use stored message.chat_time and skip an entire turn with missing time', async t => {
      const store = new Store(':memory:'), history = new HistoryService(store);
      t.after(() => { history.close(); store.close(); });
      const {scopeId} = store.bindProject('P','/project','S','http://fixture','cursor-cli');
      const session = store.registerSession({agentType:'cursor-cli',nativeSessionId:'local',cwd:'/project'});
      const start='2026-12-01T01:00:00.000Z', end='2026-12-01T01:01:00.000Z', cutoff='2026-12-02T00:00:00.000Z';
      for (const [key,complete] of [['good',true],['missing',true],['receipt',true],['open',false]] as const) {
          const turn = store.startTurn(session.id,key,false);
          for (const [role,time] of [['user',start],['assistant',end]]) {
              const timed = key!=='receipt' && !(key==='missing' && role==='assistant');
              store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
                  .run(session.id,turn.id,key+role,JSON.stringify({createdAt:cutoff}),JSON.stringify({role,content:key,...(timed?{chat_time:time}:{})}),cutoff);
          }
          if (complete) store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(end,turn.id);
      }
      const selected = await history.selectTurns(scopeId,start,cutoff,1000);
      assert.deepEqual(selected.turns.map(turn=>turn.turnKey),['good']);
      assert.equal(selected.skipped,2);
      const {records} = await history.materializeSelected(scopeId,selected.turns,cutoff);
      assert.deepEqual(records.map(record=>record.sourceId),['gooduser','goodassistant']);
      store.db.prepare("UPDATE traces SET message=? WHERE sourceId='gooduser'").run(JSON.stringify({role:'user',content:'changed'}));
      assert.deepEqual(await history.materializeSelected(scopeId,selected.turns,cutoff),{records:[],skipped:1});
  });

  test('Kimi rechecks session ownership against the latest index revision before materialization', async t => {
      const home=await mkdtemp(join(tmpdir(),'pm-history-kimi-')), directory=join(home,'.kimi-code/sessions/A');
      await mkdir(join(directory,'agents','main'),{recursive:true});
      const store=new Store(':memory:'), history=new HistoryService(store,{home});
      t.after(async()=>{history.close();store.close();await rm(home,{recursive:true,force:true});});
      const {scopeId}=store.bindProject('P','/project','s','http://fixture','kimi-code');
      const from='2026-12-01T00:00:00.000Z', cutoff='2026-12-02T00:00:00.000Z';
      const index=join(home,'.kimi-code/session_index.jsonl');
      const entry=(cwd:string)=>JSON.stringify({sessionId:'A',sessionDir:directory,workDir:cwd})+'\n';
      await writeFile(index,entry('/project'));
      await writeFile(join(directory,'agents/main/wire.jsonl'),[
          {id:'q',type:'message',timestamp:from,message:{role:'user',content:'q'}},
          {id:'a',type:'message',timestamp:from,message:{role:'assistant',content:'a'}},
          {type:'turn.completed',timestamp:from},
      ].map(x=>JSON.stringify(x)).join('\n'));
      const selected=await history.selectTurns(scopeId,from,cutoff,100);
      assert.equal(selected.turns.length,1);
      await writeFile(index,entry('/project')+entry('/other'));
      assert.deepEqual(await history.materializeSelected(scopeId,selected.turns,cutoff),{records:[],skipped:1});
      assert.equal(store.row('SELECT COUNT(*) n FROM traces')?.n,0);
  });
}

// auto-history-service
{
  async function fixture(t: TestContext, daysAgo = 1) {
      const dir = await mkdtemp(join(tmpdir(), 'pm-automatic-'));
      const roots = join(dir, 'logs'), root = join(dir, 'project'), data = join(dir, 'data');
      await mkdir(roots); await mkdir(root);
      const open = () => new PluginService(data, { home: dir, codexRoots: [roots] });
      let service = open();
      t.after(async () => { await service.stop(); await rm(dir, {recursive:true,force:true}); });
      service.configure({ apiKey:'fixture', uploadMaxTokens:850 });
      const sent: {session:string; messages:any[]; space:string}[] = [];
      let failOnce = false;
      function mockCloud() { accountSpaces(service, 'one','fixture');
          service.cloud.call = async (endpoint, input: any) => {
              switch (endpoint) {
              case 'get/memory': return {topic_detail_list:[]} as any;
              case 'get/status': return {status:'completed',memory_views:{project:{memory_ids:[]}}} as any;
              case 'add/message': {
                  sent.push({session:input.conversation_id,messages:input.messages,space:input.space_ids[0]});
                  if (failOnce) { failOnce = false; throw new Error('retry'); }
                  return {success:true,task_id:'receipt-'+sent.length} as any;
              }
              default: throw new Error('unexpected '+endpoint);
              }
          };
      }
      mockCloud();
      const time = (hour:number, second = 0) => {
          const d=new Date(); d.setUTCDate(d.getUTCDate()-daysAgo); d.setUTCHours(hour,0,second,0); return d.toISOString();
      };
      for (const [id,hours] of [['A',[9,11]],['B',[10]]] as const) {
          const rows: object[] = [{type:'session_meta',timestamp:time(hours[0]),payload:{id,cwd:root,source:'cli'}}];
          for (const h of hours) {
              const key=id+h;
              rows.push({type:'event_msg',timestamp:time(h,1),payload:{type:'task_started',turn_id:key}},
                  {type:'response_item',timestamp:time(h,2),payload:{type:'message',id:key,role:'user',content:key+'甲'.repeat(100)}},
                  {type:'response_item',timestamp:time(h,3),payload:{type:'message',id:key+'r',role:'assistant',phase:'final_answer',content:key+'乙'.repeat(100)}},
                  {type:'event_msg',timestamp:time(h,4),payload:{type:'task_complete',turn_id:key}});
          }
          await writeFile(join(roots,'rollout-'+id+'.jsonl'),rows.map(row=>JSON.stringify(row)).join('\n')+'\n');
      }
      const { id: hostProjectId } = codexProject(service.store, root, ['A', 'B']);
      return {get service(){return service;},hostProjectId,roots,time,sent,
          bind: (id:string) => service.bindProject({hostProjectId,agentType:'codex-cli',spaceId:id}),
          failNext(){failOnce=true;},async reopen(){await service.stop();service=open();mockCloud();}};
  }

  test('expired native history survives restart for a new Space only, without restoring traces or retaining accepted bodies',async t=>{
      const f=await fixture(t,14);
      f.service.configure({historyLookback:{count:30,unit:'days'}});
      accountSpaces(f.service,'one','two');
      const {scopeId}=await f.bind('one');
      await f.service.sync();
      const original=f.sent.flatMap(batch=>batch.messages);
      assert.equal(original.length,6);
      assert.equal(original[0].chat_time,f.time(9,2));
      assert.equal(f.service.store.row('SELECT COUNT(*) n FROM traces')!.n,6);
      f.service.store.db.prepare('UPDATE traces SET createdAt=?').run(new Date(Date.now()-8*86400000).toISOString());
      await f.service.sync();
      assert.equal(f.service.store.row('SELECT COUNT(*) n FROM traces')!.n,0);
      assert.equal(f.service.store.row("SELECT 1 FROM batches WHERE messages<>'[]'"),undefined);
      await f.reopen();
      accountSpaces(f.service,'one','two');
      await f.bind('two');
      await f.service.sync();
      assert.deepEqual(f.sent.filter(batch=>batch.space==='two').flatMap(batch=>batch.messages),original);
      for (const space of ['one','two']) {
          f.service.unbind(scopeId,space);
          await f.bind(space);
          await f.service.sync();
          assert.equal(f.sent.filter(batch=>batch.space===space).flatMap(batch=>batch.messages).length,6);
      }
      assert.equal(f.service.store.row('SELECT COUNT(*) n FROM traces')!.n,0);
      assert.equal(f.service.store.row("SELECT 1 FROM batches WHERE messages<>'[]'"),undefined);
      assert.equal(f.service.store.row('SELECT 1 FROM auto_history_records'),undefined);
      assert.deepEqual(f.service.store.rows('PRAGMA foreign_key_check'),[]);
  });

  test('a job registration error rolls the binding back',async t=>{
      const f=await fixture(t);
      f.service.store.db.exec("CREATE TRIGGER fail_job BEFORE INSERT ON auto_history_jobs BEGIN SELECT RAISE(ABORT,'fixture job failure'); END");
      await assert.rejects(f.bind('one'),/fixture job failure/);
      assert.equal(f.service.store.row("SELECT spaceId FROM bindings WHERE spaceId='one'"),undefined);
  });

  test('a local HTTP binding automatically uploads ordered timestamped batches over HTTP without an explicit sync', async t => {
      const f = await fixture(t), batches: {user_id:string;space_ids:string[];messages:{content:string;chat_time:string}[]}[] = [];
      const cloud = createServer(async (req,res) => {
          const chunks = [];
          for await (const chunk of req) chunks.push(chunk);
          const input = JSON.parse(Buffer.concat(chunks).toString());
          let data;
          switch (req.url) {
          case '/get/memory': data = {topic_detail_list:[]}; break;
          case '/add/message':
              batches.push(input);
              data = {success:true,task_id:'local-'+batches.length}; break;
          case '/get/status': data = {status:'completed',memory_views:{project:{}}}; break;
          default: res.writeHead(404).end(); return;
          }
          res.writeHead(200,{'Content-Type':'application/json'}).end(JSON.stringify({code:0,data}));
      });
      async function listen(server: Server) {
          await new Promise<void>(resolve => server.listen(0,'127.0.0.1',resolve));
          t.after(() => new Promise<void>(resolve => server.close(() => resolve())));
          const address = server.address();
          assert.ok(address && typeof address === 'object');
          return 'http://127.0.0.1:'+address.port;
      }
      f.service.configure({baseUrl:await listen(cloud)});
      Reflect.deleteProperty(f.service.cloud,'call');
      const local = await listen(createLocalServer(f.service));
      f.service.start();
      const configure = (body: Record<string, unknown>) => fetch(local+'/api/config',{method:'PUT',
          headers:{'Content-Type':'application/json'}, body:JSON.stringify(body)});
      const preview = await configure({userId:'Alice-01'});
      assert.equal(preview.status,409);
      assert.equal(f.service.config.value.userId,'memos-cli');
      const { userIdChange } = await preview.json();
      const settings = await configure({userId:'Alice-01',confirmUserIdChange:userIdChange.confirmationToken});
      assert.equal(settings.status,200);
      assert.equal((await settings.json()).userId,'Alice-01');
      const response = await fetch(local+'/api/projects',{method:'POST',headers:{'Content-Type':'application/json'},
          body:JSON.stringify({hostProjectId:f.hostProjectId,agentType:'codex-cli',spaceId:'fixture'})});
      assert.equal(response.status,200,await response.text());
      await t.waitFor(() => assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done'),{timeout:10000});
      assert.deepEqual(batches.flatMap(b => b.messages.map(m=>m.chat_time)),
          [f.time(9,2),f.time(9,3),f.time(11,2),f.time(11,3),f.time(10,2),f.time(10,3)]);
      assert.ok(batches.length>1 && batches.every(b=>b.space_ids.length===1 && b.space_ids[0]==='fixture'));
      assert.ok(batches.every(b=>b.user_id==='Alice-01'));
  });

  test('an interrupted automatic scan rebuilds its unpublished manifest after restart without a Viewer or explicit sync', async t => {
      const f = await fixture(t);
      await f.bind('one');
      const job = f.service.store.row('SELECT id,phase FROM auto_history_jobs')!;
      assert.equal(job.phase,'scan');
      // A crash may leave selection rows that were never published as phase=upload.
      f.service.store.db.prepare('INSERT INTO auto_history_sessions(jobId,position,turns) VALUES(?,?,?)')
          .run(Number(job.id),999,'[]');
      await f.reopen();
      f.service.start();
      await t.waitFor(() => assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done'),{timeout:10000});
      assert.equal(f.service.store.row('SELECT COUNT(*) n FROM auto_history_sessions')?.n,0);
      assert.deepEqual(f.sent.flatMap(batch=>batch.messages.map(message=>message.chat_time)),
          [f.time(9,2),f.time(9,3),f.time(11,2),f.time(11,3),f.time(10,2),f.time(10,3)]);
      assert.ok(f.sent.every(batch=>batch.space==='one'));
      const ids = f.sent.flatMap(batch=>batch.messages.map(message=>message.id));
      assert.equal(new Set(ids).size,ids.length);
  });

  test('rebinding during a send waits for the earlier receipt and resumes automatically after a definitive rejection', async t => {
      const f = await fixture(t);
      const original = f.service.cloud.call.bind(f.service.cloud);
      let rejectOld: ((reason: Error) => void) | undefined;
      let first = true;
      f.service.cloud.call = async (endpoint,body,context) => {
          if (endpoint === 'add/message' && first) {
              first = false;
              return new Promise((_resolve,reject) => {rejectOld = reject;});
          }
          return original(endpoint,body,context);
      };
      f.service.start();
      const bound = await f.bind('one');
      try {
          await t.waitFor(() => assert.ok(rejectOld),{timeout:5000});
          f.service.unbind(bound.scopeId,'one');
          await f.bind('one');
          // Both jobs target the same cloud destination. The old request still has no receipt.
          await new Promise(resolve => setTimeout(resolve,25));
          assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'scan');
      } finally { rejectOld?.(Object.assign(new Error('explicit rejection'),{uncertain:false})); }
      await t.waitFor(() => assert.equal(f.service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done'),{timeout:10000});
      assert.equal(f.sent.flatMap(batch=>batch.messages).length,6);
  });
}

// automatic-history-batching-restart
{
  test('automatic historical sessions resume after partial upload and restart with ordered batches and durable receipts',async t=>{
   const dir=await mkdtemp(join(tmpdir(),'pm-history-batches-')),sources=join(dir,'sources'),root=join(dir,'project');
   await mkdir(sources);await mkdir(root);
   const day = (offset:number) => new Date(Date.now() - offset * 86400000).toISOString().slice(0,10);
   const dates = {old:day(2),new:day(1)};
   const row=(type:string,payload:object,time:string)=>JSON.stringify({type,payload,timestamp:time})+'\n';
   for(const [file,id] of [['rollout-a-new.jsonl','new'],['rollout-z-old.jsonl','old']] as const) {
    const date=dates[id];
    let body=row('session_meta',{id,cwd:root,source:'cli'},date+'T00:00:00Z')+row('event_msg',{type:'task_started',turn_id:'turn-'+id},date+'T00:00:01Z');
    body+=row('response_item',{type:'message',id:'user-'+id,role:'user',content:id+'甲'.repeat(100)},date+'T00:00:02Z');
    if(id==='old')body+=row('response_item',{type:'message',id:'huge',role:'assistant',content:'大'.repeat(1000)},date+'T00:00:03Z');
    body+=row('response_item',{type:'message',id:'answer-'+id,role:'assistant',content:id+'乙'.repeat(100),phase:'final_answer'},date+'T00:00:04Z')+row('event_msg',{type:'task_complete',turn_id:'turn-'+id},date+'T00:00:05Z');
    await writeFile(join(sources,file),body);
   }
   const data=join(dir,'data');let service=new PluginService(data,{home:dir,codexRoots:[sources]});
   t.after(async()=>{await service.stop();await rm(dir,{recursive:true,force:true});});
   service.configure({apiKey:'fixture-key',uploadMaxTokens:800}); accountSpaces(service, 'A','B');
   const { id: hostProjectId } = codexProject(service.store, root, ['old', 'new']);
   const project=await service.bindProject({hostProjectId,spaceId:'A',agentType:'codex-cli'});
   assert.equal(service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'scan');
   assert.equal(service.store.rows('SELECT id FROM traces').length,0);
   let pauseAfterFirst = true;
   const imported: string[][] = [];
   const { call, uploads } = captureUploads();
   const send: typeof call = async <T>(endpoint: string, body: unknown) => {
     if (endpoint === 'add/message') {
       if (pauseAfterFirst) { pauseAfterFirst=false;service.configure({paused:true}); }
       const sessions = service.store.rows('SELECT nativeSessionId FROM sessions ORDER BY nativeSessionId');
       imported.push(sessions.map(row => String(row.nativeSessionId)));
     }
     return call<T>(endpoint, body);
   };
   service.cloud.call=send;
   await service.sync();
   assert.equal(uploads.length,1);assert.deepEqual(imported,[['old']]);
   assert.equal(service.config.value.paused,true);
   assert.equal(service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'upload');
   const accepted = service.store.rows("SELECT id,messages,attempts,status FROM batches WHERE uploaded=1 ORDER BY id");
   assert.equal(accepted.length,1);
   service.store.bind(project.scopeId,'B',service.config.value.baseUrl);
   const manifest = service.store.rows('SELECT * FROM auto_history_sessions ORDER BY position');
   await service.stop();service=new PluginService(data,{home:dir,codexRoots:[sources]});service.cloud.call=send; accountSpaces(service, 'A','B');
   assert.deepEqual(service.store.rows('SELECT * FROM auto_history_sessions ORDER BY position'),manifest);
   await service.sync();assert.equal(uploads.length,1);
   service.configure({paused:false});
   await service.sync();
   assert.equal(uploads.length,4);assert.ok(uploads.every(body=>countUploadText(JSON.stringify(body))<=800));
   assert.deepEqual(uploads.map(body=>String(body.messages[0]!.content).slice(0,3)),['old','大大大','大大大','new']);
   assert.deepEqual(imported,[['old'],['old'],['old'],['new','old']]);
   assert.ok(uploads.every(body=>body.space_ids[0]==='A'));
   assert.equal(service.store.rows('SELECT id FROM traces').length,5);
   assert.equal(service.store.row('SELECT phase FROM auto_history_jobs')?.phase,'done');
   for (const frozen of accepted) assert.deepEqual(service.store.row('SELECT id,messages,attempts,status FROM batches WHERE id=?',String(frozen.id)),frozen);
   const messages = uploads.flatMap(body=>body.messages);
   const originals = [
     {content:'old'+'甲'.repeat(100),chat_time:dates.old+'T00:00:02.000Z'},
     {content:'大'.repeat(1000),chat_time:dates.old+'T00:00:03.000Z'},
     {content:'old'+'乙'.repeat(100),chat_time:dates.old+'T00:00:04.000Z'},
     {content:'new'+'甲'.repeat(100),chat_time:dates.new+'T00:00:02.000Z'},
     {content:'new'+'乙'.repeat(100),chat_time:dates.new+'T00:00:04.000Z'},
   ];
   assert.equal(messages.map(message=>message.content).join(''),originals.map(message=>message.content).join(''));
   assert.ok(messages.every(message=>message.chat_time===originals.find(original=>original.content.startsWith(String(message.content).slice(0,4)))?.chat_time));
   await service.sync();assert.equal(uploads.length,4);
   service.unbind(project.scopeId,'B');
   await service.bindProject({hostProjectId,spaceId:'B',agentType:'codex-cli'});
   await service.sync();assert.equal(uploads.length,8);
   assert.ok(uploads.slice(4).every(body=>body.space_ids[0]==='B'));
   const frozen=service.store.rows("SELECT id,messages,attempts,status FROM batches WHERE uploaded=1 ORDER BY id");
   await service.stop();service=new PluginService(data,{home:dir,codexRoots:[sources]});service.cloud.call=send; accountSpaces(service, 'A','B');
   await service.sync();
   assert.equal(uploads.length,8);assert.deepEqual(service.store.rows("SELECT id,messages,attempts,status FROM batches WHERE uploaded=1 ORDER BY id"),frozen);
  });
}
