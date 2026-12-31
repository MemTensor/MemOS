import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rm, utimes } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { zstdCompressSync } from 'node:zlib';
import { transcriptLines, readTranscript } from '../../src/adapters/_shared/transcript.ts';
import { historyTime as dshTime } from '../../src/adapters/deepseek-harness/history.ts';
import { historyTime as piTime } from '../../src/adapters/pi/history.ts';
import { historyTime as claudeTime } from '../../src/adapters/claude-code/history.ts';
import { historyTime as kimiTime } from '../../src/adapters/kimi-code/history.ts';
import { historyTime as workbuddyTime } from '../../src/adapters/workbuddy/normalize.ts';
import { Store } from '../helpers/configured-service.ts';
import { HistoryService } from '../../src/server/history.ts';

async function fixture(t: test.TestContext, agent = 'deepseek-harness') {
  const home = await mkdtemp(join(tmpdir(), 'pm-progressive-'));
  const store = new Store(':memory:'), history = new HistoryService(store, {home});
  const {scopeId} = store.bindProject('P', '/project', 'space', 'http://fixture', agent);
  t.after(async () => {history.close(); store.close(); await rm(home, {recursive:true, force:true});});
  return {home, store, history, scopeId};
}
const from = '2026-12-01T00:00:00.000Z', cutoff = '2026-12-03T00:00:00.000Z';
const stamp = (hour: number) => '2026-12-02T' + String(hour).padStart(2,'0') + ':00:00.000Z';

test('DSH reads all zstd frames, preserves Unicode and uses native millisecond clocks for messages and turn completion', async t => {
  const f = await fixture(t), dir = join(f.home,'.dsh/sessions/project/session-one');
  await mkdir(dir,{recursive:true});
  const rows = [
    {type:'session',id:'session-one',cwd:'/project',createdAt:Date.parse(from)},
    {type:'user/message',seq:1,time:Date.parse(stamp(10)),timestamp:'2099-01-01T00:00:00Z',data:{id:'question',role:'user',source:{kind:'user'},content:'中文🙂'}},
    {type:'assistant/message',seq:2,time:Date.parse(stamp(11)),data:{message:{id:'answer',role:'assistant',content:'收到'}}},
    {type:'turn/end',seq:3,time:Date.parse(stamp(12)),data:{turn:1}},
  ];
  const bytes=Buffer.from(rows.map(x=>JSON.stringify(x)).join('\n')+'\n');
  const split=bytes.indexOf(Buffer.from('🙂'))+2;
  await writeFile(join(dir,'session.v4.jsonl.zstd'),Buffer.concat([bytes.subarray(0,split),bytes.subarray(split)].map(x=>zstdCompressSync(x))));
  const selected=await f.history.selectTurns(f.scopeId,from,cutoff,1);
  assert.equal(selected.turns.length,1);
  assert.equal(selected.turns[0]!.completedAt,stamp(12));
  await f.history.materializeSelected(f.scopeId,selected.turns,cutoff);
  const messages=f.store.rows('SELECT message FROM traces ORDER BY id').map(row=>JSON.parse(String(row.message)));
  assert.deepEqual(messages.map(m=>m.chat_time),[stamp(10),stamp(11)]);
  assert.equal(messages[0]!.content,'中文🙂');
});

test('file sources are read by mtime but older mtime cannot hide a newer eligible turn', async t => {
  const f=await fixture(t,'pi'),dir=join(f.home,'.pi/agent/sessions/project');await mkdir(dir,{recursive:true});
  for(const [id,hour,mtime] of [['A',12,1],['B',10,2]] as const) {
    const path=join(dir,id+'.jsonl');
    await writeFile(path,[
      {type:'session',id,cwd:'/project',timestamp:from},
      {type:'message',id:id+'-user',timestamp:stamp(hour),message:{role:'user',content:id}},
      {type:'message',id:id+'-reply',timestamp:stamp(hour),message:{role:'assistant',content:'done',stopReason:'stop'}},
    ].map(x=>JSON.stringify(x)).join('\n')+'\n');
    await utimes(path,mtime,mtime);
  }
  const reads:string[]=[],h=f.history as any,read=h.sourceTurns.bind(h);
  h.sourceTurns=(...args:any[])=>{reads.push(args[1].nativeSessionId);return read(...args);};
  const selected=await f.history.selectTurns(f.scopeId,from,cutoff,1);
  assert.deepEqual(reads,['B','A']);
  assert.equal(selected.turns[0]!.sessionId,'A');
});

test('invalid recent turns do not consume the valid history limit and agent-specific clocks do not guess other fields', async t => {
  const f=await fixture(t,'pi'),dir=join(f.home,'.pi/agent/sessions/project');await mkdir(dir,{recursive:true});
  await writeFile(join(dir,'session.jsonl'),[
    {type:'session',id:'session',cwd:'/project',timestamp:from},
    {type:'message',id:'valid',timestamp:stamp(10),message:{role:'user',content:'valid'}},
    {type:'message',id:'valid-reply',timestamp:stamp(11),message:{role:'assistant',content:'done',stopReason:'stop'}},
    {type:'message',id:'invalid',time:Date.parse(stamp(12)),message:{role:'user',content:'no native timestamp'}},
    {type:'message',id:'invalid-reply',timestamp:stamp(13),message:{role:'assistant',content:'done',stopReason:'stop'}},
  ].map(x=>JSON.stringify(x)).join('\n')+'\n');
  const selected=await f.history.selectTurns(f.scopeId,from,cutoff,1);
  assert.equal(selected.turns.length,1);
  assert.equal(selected.turns[0]!.turnKey,'valid');
});

test('trusted local completion bounds skip older message bodies after the latest valid turn fills the limit', async t => {
  const f=await fixture(t,'qwen-code');
  const ids=new Map<string,string>();
  for(const [id,hour] of [['old',10],['new',12]] as const) {
    const session=f.store.registerSession({agentType:'qwen-code',nativeSessionId:id,cwd:'/project'});
    const turn=f.store.startTurn(session.id,id,false);ids.set(id,String(turn.id));
    f.store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
      .run(session.id,String(turn.id),id,'{}',JSON.stringify({role:'user',content:id,chat_time:stamp(hour)}),stamp(hour));
    f.store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(stamp(hour),String(turn.id));
  }
  const reads:string[]=[],h=f.history as any,read=h.storedTurn.bind(h);
  h.storedTurn=(...args:any[])=>{reads.push(args[2]);return read(...args);};
  const selected=await f.history.selectTurns(f.scopeId,from,cutoff,1);
  assert.equal(selected.turns[0]!.sessionId,'new');
  assert.deepEqual(reads,[ids.get('new')]);
});


test('cancellation prevents opening later file headers', async t => {
  const f=await fixture(t,'pi'),dir=join(f.home,'.pi/agent/sessions/project');await mkdir(dir,{recursive:true});
  for(const [id,mtime] of [['old',1],['new',2]] as const) {
    const path=join(dir,id+'.jsonl');
    await writeFile(path,[{type:'session',id,cwd:'/project',timestamp:from},
      {type:'message',id:id+'-u',timestamp:stamp(10),message:{role:'user',content:id}},
      {type:'message',id:id+'-a',timestamp:stamp(11),message:{role:'assistant',content:'done',stopReason:'stop'}},
    ].map(x=>JSON.stringify(x)).join('\n')+'\n');await utimes(path,mtime,mtime);
  }
  const headers:string[]=[],h=f.history as any,header=h.header.bind(h),read=h.sourceTurns.bind(h);let readBody=false;
  h.header=(path:string)=>{headers.push(path);return header(path);};
  h.sourceTurns=(...args:any[])=>{readBody=true;return read(...args);};
  await assert.rejects(f.history.selectTurns(f.scopeId,from,cutoff,1,()=>{if(readBody)throw new Error('cancelled');}),/cancelled/);
  assert.deepEqual(headers,[join(dir,'new.jsonl')]);
});

test('shared JSONL reader handles empty frames, partial final records and early iterator return', async t => {
  const f=await fixture(t),path=join(f.home,'transcript.jsonl.zstd');
  const lines=['{"id":"first","message":{"role":"user","content":"one"}}\n','', '{"id":"second","message":{"role":"assistant","content":"two"}}\n','{"partial"'];
  await writeFile(path,Buffer.concat(lines.map(s=>zstdCompressSync(s))));
  const iterator=transcriptLines(path);assert.equal((await iterator.next()).value,lines[0]!.trim());
  await iterator.return(undefined);
  const rows=await readTranscript(path,'fixture');
  assert.equal(rows.length,2);assert.deepEqual(rows.map(row=>row.message?.role),['user','assistant']);
});

test('each generic file adapter resolves its own native clock without borrowing DSH event time', () => {
  assert.equal(dshTime({time:1000,timestamp:'2099-01-01T00:00:00Z'}),'1970-01-01T00:00:01.000Z');
  assert.equal(dshTime({timestamp:stamp(10)}),undefined);
  for(const parse of [piTime,claudeTime,kimiTime,workbuddyTime]) {
    assert.equal(parse({time:Date.parse(stamp(12))}),undefined);
    assert.equal(parse({timestamp:stamp(10),time:Date.parse(stamp(12))}),stamp(10));
  }
  assert.equal(claudeTime({timestamp:stamp(12),message:{timestamp:stamp(10)}}),stamp(10));
  assert.equal(kimiTime({data:{timestamp:stamp(10)}}),stamp(10));
});


test('trusted bounds compare instants rather than lexicographic timezone spellings', async t => {
  const f=await fixture(t,'qwen-code');
  for(const [id,times] of [['A',['2026-12-02T11:00:00+02:00','2026-12-02T10:50:00Z']],['B',['2026-12-02T11:15:00+01:00']]] as const) {
    const session=f.store.registerSession({agentType:'qwen-code',nativeSessionId:id,cwd:'/project'});
    for(const [i,time] of times.entries()) {
      const turn=f.store.startTurn(session.id,id+i,false);
      f.store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
        .run(session.id,String(turn.id),id+i,'{}',JSON.stringify({role:'user',content:id+i,chat_time:new Date(time).toISOString()}),cutoff);
      f.store.db.prepare('UPDATE turns SET completedAt=? WHERE id=?').run(time,String(turn.id));
    }
  }
  const selected=await f.history.selectTurns(f.scopeId,from,cutoff,1);
  assert.equal(selected.turns[0]!.sessionId,'A');
  assert.equal(selected.turns[0]!.turnKey,'A1');
});


test('cancellation interrupts a long native turn before reading the remaining rows', async t => {
  const f=await fixture(t,'pi'),dir=join(f.home,'.pi/agent/sessions/project');
  await mkdir(dir,{recursive:true});
  const rows=[{type:'session',id:'long',cwd:'/project',timestamp:from},
    {type:'message',id:'user',timestamp:stamp(10),message:{role:'user',content:'question'}},
    ...Array.from({length:200},(_,i)=>({type:'message',id:'assistant-'+i,timestamp:stamp(11),message:{role:'assistant',content:'part'}})),
    {type:'message',id:'final',timestamp:stamp(12),message:{role:'assistant',content:'done',stopReason:'stop'}}];
  await writeFile(join(dir,'long.jsonl'),rows.map(row=>JSON.stringify(row)).join('\n')+'\n');
  const h=f.history as any,read=h.nativeRows.bind(h);let count=0;
  h.nativeRows=async function*(...args:any[]) {for await(const row of read(...args)){count++;yield row;}};
  await assert.rejects(f.history.selectTurns(f.scopeId,from,cutoff,1,()=>{if(count>=64)throw new Error('cancelled');}),/cancelled/);
  assert.equal(count,64);
});


test('an invalid later copy of a native turn cannot leave its stale valid copy in the selection', async t => {
  const f=await fixture(t,'pi'),dir=join(f.home,'.pi/agent/sessions/project');
  await mkdir(dir,{recursive:true});
  await writeFile(join(dir,'copies.jsonl'),[
    {type:'session',id:'copies',cwd:'/project',timestamp:from},
    {type:'message',id:'older',timestamp:stamp(8),message:{role:'user',content:'older'}},
    {type:'message',id:'older-final',timestamp:stamp(9),message:{role:'assistant',content:'done',stopReason:'stop'}},
    {type:'message',id:'same',timestamp:stamp(10),message:{role:'user',content:'first copy'}},
    {type:'message',id:'first-final',timestamp:stamp(11),message:{role:'assistant',content:'done',stopReason:'stop'}},
    {type:'message',id:'same',time:Date.parse(stamp(12)),message:{role:'user',content:'replacement without native timestamp'}},
    {type:'message',id:'last-final',timestamp:stamp(13),message:{role:'assistant',content:'done',stopReason:'stop'}},
  ].map(row=>JSON.stringify(row)).join('\n')+'\n');
  const selected=await f.history.selectTurns(f.scopeId,from,cutoff,1);
  assert.equal(selected.turns[0]!.turnKey,'older');
});

test('WorkBuddy filters before history splitting, completion, selection and materialization',async t=>{
  const {home,history,store,scopeId}=await fixture(t,'workbuddy');
  const dir=join(home,'.workbuddy/projects/test');
  await mkdir(dir,{recursive:true});
  const path=join(dir,'source.jsonl');
  const compact={type:'message',role:'user',id:'s1',sessionId:'s',generation_id:'fake',content:'INTERNAL_SUMMARY',
    providerData:{isCompactInternal:true},status:'failed',timestamp:stamp(11)};
  const rows=[
    {id:'s',sessionId:'s',cwd:'/project'},
    {id:'q',type:'message',role:'user',sessionId:'s',content:'question',timestamp:stamp(10),providerData:{startsNewUserRequest:true,conversationRequestId:'request'}},
    compact,
    {id:'a',type:'message',role:'assistant',sessionId:'s',content:'answer',status:'completed',timestamp:stamp(12),
      providerData:{conversationRequestId:'request'}},
    {type:'acp-terminal-state',requestId:'request',parentId:'a',stopReason:'end_turn',timestamp:stamp(12)},
    {...compact,id:'s2',timestamp:stamp(13)},
  ];
  await writeFile(path,rows.map(row=>JSON.stringify(row)).join('\n')+'\n');
  const selected=await history.selectTurns(scopeId,from,cutoff,3);
  assert.deepEqual(selected.turns.map(x=>[x.turnKey,x.completedAt]),[['request',stamp(12)]]);
  await history.materializeSelected(scopeId,selected.turns,cutoff);
  const traces=store.rows('SELECT sourceId,raw,message FROM traces ORDER BY id');
  assert.equal(traces[0]?.sourceId,store.sourceKey('workbuddy:s:message:q'));
  assert.doesNotMatch(JSON.stringify(traces),/INTERNAL_SUMMARY/);
  assert.deepEqual(traces.map(x=>JSON.parse(String(x.message))).map(m=>[m.content,m.chat_time]),
    [['question',stamp(10)],['answer',stamp(12)]]);
});

test('Claude history cannot take an internal snapshot or summary as a prompt, stop or failure',async t=>{
  const {home,history,store,scopeId}=await fixture(t,'claude-code');
  const dir=join(home,'.claude/projects/project');
  await mkdir(dir,{recursive:true});
  const summary={type:'user',isCompactSummary:true,promptId:'internal',message:{role:'user',content:'summary',stop_reason:'end_turn'}};
  const rows=[
    {type:'user',promptId:'p',message:{role:'user',content:'question'}},
    {type:'api-request-blob',message:{role:'user',content:'snapshot'}},
    summary,
    {type:'assistant',message:{role:'assistant',content:'answer',stop_reason:'end_turn'}},
    {...summary,status:'failed'},
  ];
  await writeFile(join(dir,'s.jsonl'),rows.map((r,i)=>JSON.stringify({...r,uuid:String(i),cwd:'/project',sessionId:'s',timestamp:stamp(i+1)})).join('\n')+'\n');
  const selected=await history.selectTurns(scopeId,from,cutoff,5);
  assert.deepEqual(selected.turns.map(t=>[t.turnKey,t.completedAt]),[['p',stamp(4)]]);
  await history.materializeSelected(scopeId,selected.turns,cutoff);
  const messages=store.rows('SELECT message FROM traces ORDER BY id').map(r=>JSON.parse(String(r.message)));
  assert.deepEqual(messages.map(m=>[m.content,m.chat_time]),[['question',stamp(1)],['answer',stamp(4)]]);
});

for(const requestId of [undefined,'first-request'])test('WorkBuddy keeps completed history stable when compaction is appended, request ID '+requestId,async t=>{
  const {home,history,store,scopeId}=await fixture(t,'workbuddy');
  const dir=join(home,'.workbuddy/projects/test');
  await mkdir(dir,{recursive:true});
  const path=join(dir,'s.jsonl');
  const rows=[
    {id:'u1',role:'user',content:'question',timestamp:stamp(9),providerData:{conversationRequestId:requestId,startsNewUserRequest:true}},
    {id:'a1',role:'assistant',content:'answer',timestamp:stamp(10),status:'completed',providerData:{conversationRequestId:requestId}},
    {type:'acp-terminal-state',requestId,parentId:'a1',stopReason:'end_turn',timestamp:stamp(10)},
    {id:'compact',role:'user',content:'internal',timestamp:stamp(12),providerData:{isCompactInternal:true,compactType:'pre-message-auto'}},
  ];
  const save=(count:number)=>writeFile(path,rows.slice(0,count).map(row=>JSON.stringify({sessionId:'s',cwd:'/project',type:'message',...row})).join('\n')+'\n');
  await save(3);
  const selected=await history.selectTurns(scopeId,from,stamp(11),5);
  assert.equal(selected.turns.length,requestId?1:0);
  const identities=(turns:typeof selected.turns)=>turns.map(x=>[x.turnKey,x.digest,x.completedAt]);
  await save(4);
  for(const until of [stamp(11),stamp(13)]){
    const again=await history.selectTurns(scopeId,from,until,5);
    assert.deepEqual(identities(again.turns),identities(selected.turns));
  }
  const result=await history.materializeSelected(scopeId,selected.turns,stamp(11));
  assert.equal(result.skipped,0);
  await history.materializeSelected(scopeId,selected.turns,stamp(11));
  assert.deepEqual(store.rows('SELECT message FROM traces ORDER BY id').map(r=>JSON.parse(String(r.message)).content),requestId?['question','answer']:[]);
});

test('WorkBuddy ignores a late compact marker but defers a request with conflicting IDs across compaction',async t=>{
  const {home,history,scopeId}=await fixture(t,'workbuddy');
  const dir=join(home,'.workbuddy/projects/test');
  await mkdir(dir,{recursive:true});
  const path=join(dir,'s.jsonl');
  const user={role:'user',id:'u',content:'question',timestamp:stamp(1),providerData:{conversationRequestId:'one',startsNewUserRequest:true}};
  const first={role:'assistant',id:'a',content:'response',timestamp:stamp(2),providerData:{conversationRequestId:'one'}};
  const last={role:'assistant',id:'b',content:'answer',timestamp:stamp(4),providerData:{conversationRequestId:'two'},status:'completed'};
  const compact={role:'user',id:'s',content:'internal',timestamp:stamp(5),providerData:{isCompactInternal:true}};
  const select=async(rows:object[],until=stamp(6))=>{
    await writeFile(path,[...rows,{type:'acp-terminal-state',requestId:'one',parentId:'b',stopReason:'end_turn',timestamp:stamp(4)}].map(row=>JSON.stringify({sessionId:'s',cwd:'/project',type:'message',...row})).join('\n')+'\n');
    return (await history.selectTurns(scopeId,from,until,5)).turns.map(t=>[t.turnKey,t.digest]);
  };
  const initial=await select([user,first,last]);
  assert.deepEqual(initial,[]);
  assert.deepEqual(await select([user,first,last,compact]),initial);
  assert.deepEqual(await select([user,first,compact,last],stamp(4)),initial);
  assert.deepEqual(await select([user,first,{...compact,timestamp:stamp(3)},last]),[]);
});
