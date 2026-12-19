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
