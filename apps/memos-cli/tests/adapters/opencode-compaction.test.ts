import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import type { AgentEvent } from '../../src/adapters/types.ts';
import { captureRecords, openCodeTurnOwner } from '../../src/adapters/opencode-v1/extension/capture.ts';
import { createHooks } from '../../src/adapters/opencode-v1/extension/index.ts';
import type { Data } from '../../src/adapters/opencode-v1/extension/bridge.ts';
import { HistoryService } from '../../src/server/history.ts';
import { Store } from '../../src/storage/store.ts';

function fixturePath(home:string) {
  const dir=join(home,'.local/share/opencode');
  mkdirSync(dir,{recursive:true});
  return join(dir,'opencode.db');
}
const start = Date.parse('2026-01-02T00:00:00Z');
const text = (value:string) => ({type:'text',text:value});
function row(id:string, n:number, parts:Data[], parentID?:string, extra:Data={}) {
  const created = start+n*1000;
  return {info:{id,sessionID:'s',role:parentID?'assistant':'user',parentID,
    time:{created,...(parentID && {completed:created+100})},...extra},parts};
}
const prompt = row('u',1,[text('question'),{...text('injected'),synthetic:true}],undefined,{summary:{title:'title'}});
const control = row('c',2,[{type:'compaction',auto:true}]);
const summary = row('s1',3,[text('hidden summary')],'c',{summary:true,agent:'compaction',finish:'stop'});
const continuation = row('r',4,[{...text('internal continuation'),synthetic:true,metadata:{compaction_continue:true}}]);
const answer = row('a',5,[text('answer')],'r');

for(const agent of ['opencode-v1','kilo-cli']) test(agent+' keeps only the real turn through live compaction',async t=>{
  const store=new Store(':memory:');
  t.after(()=>store.close());
  const session=store.registerSession({agentType:agent,nativeSessionId:'s',cwd:'/fixture'});
  const events:AgentEvent[]=[];
  const rows=[prompt,control,summary,continuation,answer];
  const hooks=await createHooks({directory:'/fixture',client:{session:{messages:async()=>({data:rows})}}},async event=>{
    events.push(event);
    if(event.event==='turn-start')store.startTurn(session.id,event.turnKey!);
    store.capture(session.id,event.records??[]);
    if(event.event==='turn-end')store.finalizeTurn(session.id,event.turnKey);
    return {sessionId:'s',conversationId:event.turnKey??null,context:'',overview:''};
  },agent);
  for(const {info,parts} of [prompt,control,continuation])await hooks['chat.message']({sessionID:'s'},{message:info,parts});
  await hooks.event({event:{type:'message.updated',properties:{info:answer.info}}});
  assert.deepEqual(events.filter(e=>e.event==='turn-start').map(e=>e.turnKey),['u']);
  assert.ok(events.some(e=>e.records?.some(r=>r.message?.content==='answer'&&r.nativeTurnId==='u')));
  await hooks.event({event:{type:'session.idle',properties:{sessionID:'s'}}});
  assert.equal(events.at(-1)?.turnKey,'u');
  const messages=store.rows('SELECT message FROM traces ORDER BY id').map(row=>JSON.parse(String(row.message)));
  assert.deepEqual(messages.map(m=>[m.role,m.content,m.chat_time]),[
    ['user','question',new Date(start+1000).toISOString()],['assistant','answer',new Date(start+5000).toISOString()]]);
  assert.deepEqual(store.rows('SELECT captureStatus FROM local_turn_state').map(r=>r.captureStatus),['complete']);
  assert.doesNotMatch(JSON.stringify(events),/hidden summary|injected|internal continuation/);
});

test('OpenCode SQLite resolves automatic continuation before splitting, without counting the summary as completion',t=>{
  const home=mkdtempSync(join(tmpdir(),'opencode-test-'));
  const path=fixturePath(home);
  const store=new Store(':memory:');
  const db=new DatabaseSync(path);
  t.after(()=>{db.close();store.close();rmSync(home,{recursive:true,force:true});});
  db.exec("CREATE TABLE session(id,directory,version);INSERT INTO session VALUES('s','/fixture','1.19.6')");
  db.exec('CREATE TABLE message(id TEXT, session_id TEXT, time_created INTEGER, data TEXT); CREATE TABLE part(id TEXT, message_id TEXT, time_created INTEGER, data TEXT, session_id TEXT)');
  const add=({info,parts}:ReturnType<typeof row>)=>{
    db.prepare('INSERT INTO message VALUES (?,?,?,?)').run(info.id,'s',info.time.created,JSON.stringify(info));
    parts.forEach((part,i)=>db.prepare('INSERT INTO part VALUES (?,?,?,?,?)').run(info.id+i,info.id,info.time.created,JSON.stringify(part),'s'));
  };
  const history=new HistoryService(store,{home});
  const read=()=>[...history['openCodeTurns']({agentType:'opencode-v1',id:'scope'},{path,nativeSessionId:'s',cwd:'/fixture'},'2027-01-01')];
  [prompt,control,summary].forEach(add);
  assert.deepEqual(read(),[]);
  [continuation,answer].forEach(add);
  const turns=read();
  assert.deepEqual(turns.map(turn=>turn.key),['u']);
  assert.deepEqual(turns[0].records.map(r=>[r.nativeTurnId,r.message?.content,r.message?.chat_time]),[
    ['u','question',new Date(start+1000).toISOString()],['u','answer',new Date(start+5000).toISOString()]]);
  assert.equal(turns[0].completedAt,new Date(start+5100).toISOString());
  assert.doesNotMatch(JSON.stringify(turns),/hidden summary|injected|internal continuation/);
  add(row('u2',6,[text('question')]));
  add(row('a2',7,[text('answer two')],'u2'));
  assert.deepEqual(read().map(turn=>turn.key),['u','u2']);
});

test('compaction requires a successful matching automatic boundary before aliasing a continuation',()=>{
  const resolve=(rows:ReturnType<typeof row>[],agent='opencode-v1')=>{
    const owner=openCodeTurnOwner(agent);
    return rows.map(({info,parts})=>owner(info,parts));
  };
  const manual=row('c',2,[{type:'compaction',auto:false}]);
  const failed=row('s1',3,[text('failure')],'c',{summary:true,agent:'compaction',error:{name:'failed'}});
  const unrelated=row('s1',3,[text('other summary')],'other',{summary:true,mode:'compaction'});
  for(const rows of [[manual,summary],[control,failed],[control,unrelated],[control,summary,row('other',4,[text('unrelated')])]]) {
    assert.notEqual(resolve([prompt,...rows,continuation,answer]).at(-1),'u');
  }
  const mixed=row('m',4,[...continuation.parts,text('real input')]);
  assert.equal(resolve([prompt,control,summary,mixed]).at(-1),'m');
  assert.equal(captureRecords(mixed.info,mixed.parts,'m')[0].message?.content,'real input');
  assert.equal(resolve([prompt,summary]).at(-1),undefined);
});

test('only a synthetic Kilo replay with a matching overflow boundary can reuse the original turn',()=>{
  for(const overflow of [true,false,undefined]){
    const boundary=row('c',2,[{type:'compaction',auto:true,overflow}]);
    const copy=row('r',4,[{...text('question'),synthetic:true}]);
    const owner=openCodeTurnOwner('kilo-cli');
    const owners=[prompt,boundary,summary,copy,answer].map(({info,parts})=>owner(info,parts));
    assert.equal(owners.at(-1),overflow===undefined?'r':'u');
  }
});

test('single summary hints and unmarked repeated chat prompts cannot transfer the answer to the prior turn',async()=>{
  const overflow=row('c',2,[{type:'compaction',auto:true,overflow:true}]);
  for(const agent of ['opencode-v1','kilo-cli']){
    for(const extra of [{summary:true},{agent:'compaction'},{mode:'compaction'}]){
      const plain=row('a',5,[text('normal answer')],'u',extra);
      assert.equal(openCodeTurnOwner(agent)(plain.info,plain.parts),'u');
    }
    for(const part of [text('question'),{...text('question'),metadata:{compaction_continue:true}}]){
      const repeated=row('r',4,[part]);
      const rows=[prompt,overflow,summary,repeated,answer];
      const events:AgentEvent[]=[];
      const hooks=await createHooks({directory:'/fixture',client:{session:{messages:async()=>({data:rows})}}},async event=>{
        events.push(event);
        return {sessionId:'s',conversationId:event.turnKey??null,context:'',overview:''};
      },agent);
      for(const {info,parts} of [prompt,repeated])await hooks['chat.message']({sessionID:'s'},{message:info,parts});
      await hooks.event({event:{type:'session.idle',properties:{sessionID:'s'}}});
      assert.deepEqual(events.filter(e=>e.event==='turn-start').map(e=>[e.turnKey,e.userInput]),[['u','question'],['r','question']]);
      assert.deepEqual(events.flatMap(e=>e.records??[]).filter(r=>r.message?.content==='answer').map(r=>r.nativeTurnId),['r']);
    }
  }
  // The turn owner is responsible for suppressing compaction summaries.
  assert.equal(captureRecords(summary.info,summary.parts,'u')[0].message?.content,'hidden summary');
});

test('a summary alone never supplies the missing answer or a tool identity',async t=>{
  const store=new Store(':memory:');
  t.after(()=>store.close());
  const session=store.registerSession({agentType:'opencode-v1',nativeSessionId:'s',cwd:'/fixture'});
  const records=[prompt,control,summary,continuation,row('t',5,[{type:'tool',callID:'call',tool:'bash',state:{status:'pending'}}],'r')];
  const hooks=await createHooks({directory:'/fixture',client:{session:{messages:async()=>({data:records})}}},Object.assign(async(event:AgentEvent)=>{
    if(event.event==='turn-start')store.startTurn(session.id,event.turnKey!);
    store.capture(session.id,event.records??[]);
    if(event.event==='turn-end')store.finalizeTurn(session.id,event.turnKey);
    return {sessionId:'s',conversationId:event.turnKey??null,context:'',overview:''};
  },{createContext:async()=>({createContext:'private'})}));
  await hooks['chat.message']({sessionID:'s'},{message:prompt.info,parts:prompt.parts});
  await hooks['tool.execute.before']({sessionID:'s',callID:'call',tool:'bash'},{args:{}});
  const env={MEMOS_PM_BIND_CONTEXT:'inherited'};
  await hooks['shell.env']({cwd:'/fixture',sessionID:'s',callID:'call'},{env});
  assert.equal(env.MEMOS_PM_BIND_CONTEXT,'');
  await hooks.event({event:{type:'session.idle',properties:{sessionID:'s'}}});
  assert.equal(store.row('SELECT gapReason FROM local_turn_state')?.gapReason,'missing_assistant');
  assert.equal(store.rows('SELECT * FROM traces').length,1);
});

test('legacy OpenCode v1 history retains user attachments and removes only internal compaction parts',t=>{
  const home=mkdtempSync(join(tmpdir(),'opencode-legacy-')), path=fixturePath(home);
  const db=new DatabaseSync(path),store=new Store(':memory:'),history=new HistoryService(store,{home});
  t.after(()=>{history.close();db.close();store.close();rmSync(home,{recursive:true,force:true});});
  const session=store.registerSession({agentType:'opencode-v1',nativeSessionId:'s',cwd:'/fixture'});
  const prior=store.startTurn(session.id,'u',false);
  store.db.prepare('INSERT INTO traces(sessionId,conversationId,sourceId,raw,message,createdAt) VALUES(?,?,?,?,?,?)')
    .run(session.id,String(prior.id),'legacy:u','{"info":{"id":"u"}}','{"role":"user","content":"previous"}',new Date(start).toISOString());
  db.exec("CREATE TABLE session(id,directory,version);INSERT INTO session VALUES('s','/fixture','1.19.6')");
  db.exec('CREATE TABLE message(id TEXT, session_id TEXT, time_created INTEGER, data TEXT)');
  const insert=db.prepare('INSERT INTO message VALUES(?,?,?,?)');
  const file={type:'file',mime:'text/plain',filename:'notes.txt',url:'file:///fixture/notes.txt'};
  const literal={...text('quoted'),metadata:{compaction_continue:true}};
  for(const expected of [[file],[literal,file],'plain input']){
    db.exec('DELETE FROM message');
    const parts=[...(typeof expected==='string'?[text(expected),file]:expected),{type:'compaction',auto:true,text:'internal control'},...continuation.parts];
    for(const {info,parts:content} of [row('u',1,parts),row('a',2,[text('answer')],'u')]){
      insert.run(info.id,'s',info.time.created,JSON.stringify({...info,content:info.role==='user'&&typeof expected==='string'?expected:content,parts:content}));
    }
    const source={path,nativeSessionId:'s',cwd:'/fixture'},cutoff='2027-01-01';
    const [turn]=[...history['openCodeTurns']({agentType:'opencode-v1',id:session.objectId},source,cutoff)];
    const record=turn.records[0];
    assert.equal(record.sourceId,'legacy:u');
    assert.equal(record.nativeTurnId,'u');
    assert.equal(record.message?.chat_time,new Date(start+1000).toISOString());
    assert.deepEqual(record.message?.content,expected);
    assert.deepEqual((record.raw as Data).parts,expected);
    assert.deepEqual((record.raw as Data).info.parts,typeof expected==='string'?[text(expected),file]:expected);
    assert.doesNotMatch(JSON.stringify(turn),/internal control|internal continuation/);
    assert.equal(history['evidence']('opencode-v1','s',{...turn,source},cutoff).invalid,false);
  }
});
