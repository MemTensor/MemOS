import assert from 'node:assert/strict';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { DatabaseSync } from 'node:sqlite';
import { test, type TestContext } from 'node:test';
import type { Message } from '../../src/adapters/types.ts';
import { normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { Store } from '../helpers/configured-service.ts';
import { captureTurn } from '../../src/storage/turn-capture.ts';

const iso = (ms:number) => new Date(ms).toISOString();
function fixture(t:TestContext) {
  const home = mkdtempSync(join(tmpdir(),'zcode-source-time-'));
  const store = new Store(':memory:');
  store.bindProject('P',home,'space','https://fixture.invalid','zcode');
  const path = join(home,'.zcode/cli/db');
  mkdirSync(path,{recursive:true});
  const db = new DatabaseSync(join(path,'db.sqlite'));
  t.after(()=>{db.close();store.close();rmSync(home,{recursive:true,force:true});});
  db.exec(`CREATE TABLE message(id TEXT PRIMARY KEY,session_id TEXT,sequence INTEGER,data TEXT);
    CREATE TABLE part(id TEXT PRIMARY KEY,session_id TEXT,message_id TEXT,sequence INTEGER,data TEXT)`);
  const clock = Date.now()+1000;
  const insert = (id:string,role:string,ms:number,content:string,fields:object={},session='s',turnId='t') => {
    const data = {role,semantics:{kind:role==='user'?'user_prompt':'assistant_response'},
      time:{created:ms,completed:ms+200},anchor:{turnId,...(role==='user'?{origin:'realUser'}:{})},
      ...(role==='assistant'?{parentID:'u',finish:'stop'}:{}),...fields};
    db.prepare('INSERT INTO message VALUES(?,?,?,?)').run(id,session,role==='user'?0:7,JSON.stringify(data));
    db.prepare('INSERT INTO part VALUES(?,?,?,?,?)').run('p'+id,session,id,0,JSON.stringify({type:'text',text:content}));
  };
  const hook = (name:string,extra:object={})=>{
    const prompt = name==='UserPromptSubmit',content=prompt?'question':'answer';
    const file = join(home,name+'.jsonl');
    writeFileSync(file,JSON.stringify({message:{role:prompt?'user':'assistant',content:[{type:'text',text:content}]}}));
    return normalizeHook('zcode',{sessionId:'s',session_id:'s',turnId:'t',cwd:home,hook_event_name:name,
      transcript_path:file,timestamp:iso(clock+(prompt?-500:900)),...(prompt?{prompt:content}:{last_assistant_message:content}),...extra},{env:{HOME:home}});
  };
  const project = async (name:string,extra:object={})=>(await hook(name,extra)).records!.map(r=>normalizeTaskTrace('zcode',r)?.message);
  return {clock,store,db,insert,hook,project};
}

test('ZCode prompt precedes the database write. Stop fills both native clocks exactly once before upload',async t=>{
  const {store,clock,insert,hook}=fixture(t);
  const first=await hook('UserPromptSubmit');
  captureTurn(store,first,true);
  const rows=()=>store.rows('SELECT * FROM traces ORDER BY id');
  assert.equal(rows().length,1);
  assert.equal(JSON.parse(String(rows()[0]!.message)).chat_time,undefined);
  insert('u','user',clock,'question');
  insert('synthetic','user',clock+1,'question',{synthetic:true});
  insert('other','user',clock+2,'question',{},'foreign');
  insert('prior','user',clock+3,'question',{},'s','prior-turn');
  insert('a','assistant',clock+100,'answer');
  captureTurn(store,await hook('Stop'),true);
  captureTurn(store,await hook('Stop'),true);
  const records=rows();
  assert.equal(records.length,2);
  assert.equal(store.rows('SELECT id FROM turns').length,1);
  const upload=store.uploadTraces(String(records[0]!.sessionId),records);
  assert.deepEqual(upload.map(r=>{const m=r.message as Message;return [m.role,m.content,m.chat_time];}),
    [['user','question',iso(clock)],['assistant','answer',iso(clock+100)]]);
});

test('ZCode never dates a prompt from an identical prompt in a foreign session or turn',async t=>{
  const {insert,clock,project}=fixture(t);
  insert('other','user',clock,'question',{},'foreign');
  insert('prior','user',clock,'question',{},'s','prior-turn');
  insert('hidden','user',clock,'question',{synthetic:true});
  assert.deepEqual((await project('UserPromptSubmit')).map(m=>m?.chat_time),[undefined]);
  insert('u','user',clock+1,'question');
  assert.deepEqual((await project('UserPromptSubmit')).map(m=>m?.chat_time),[iso(clock+1)]);
  assert.deepEqual((await project('UserPromptSubmit',{sessionId:'foreign'})).map(m=>m?.chat_time),[undefined]);
  assert.deepEqual((await project('UserPromptSubmit',{turn_id:'prior-turn'})).map(m=>m?.chat_time),[undefined]);
});

test('ZCode refuses a foreign assistant parent, mismatching output and ambiguous final replies',async t=>{
  const {db,insert,clock,project}=fixture(t);
  insert('u','user',clock,'question');
  insert('a','assistant',clock+10,'answer',{parentID:'other'});
  const answer=async()=> (await project('Stop')).filter(m=>m?.role==='assistant').map(m=>m!.chat_time);
  assert.deepEqual(await answer(),[undefined]);
  insert('a2','assistant',clock+20,'wrong');
  assert.deepEqual(await answer(),[undefined]);
  db.exec("DELETE FROM message WHERE id='a2'");
  insert('a3','assistant',clock+30,'answer');
  insert('a4','assistant',clock+40,'answer');
  assert.deepEqual(await answer(),[undefined]);
});

test('ZCode missing or corrupt message storage never promotes the Hook clock or scans a supplied DB path',async t=>{
  const {db,hook,project}=fixture(t);
  db.exec('DROP TABLE part; DROP TABLE message;');
  const prompt=(await project('UserPromptSubmit',{database:'/untrusted',turnId:undefined}))[0];
  assert.equal(prompt?.content,'question');
  assert.equal(prompt?.chat_time,undefined);
  const result=await hook('Stop');
  assert.deepEqual(result.records!.map(r=>normalizeTaskTrace('zcode',r)?.message?.chat_time),[undefined]);
});

test('ZCode equal text in separate turns stays independent and an unverified prompt cannot be relabelled',async t=>{
  const {insert,clock,store,hook}=fixture(t);
  captureTurn(store,await hook('UserPromptSubmit'),true);
  insert('u','user',clock,'different question');
  insert('a','assistant',clock+10,'answer');
  captureTurn(store,await hook('Stop'),true);
  const other={turnId:'other'};
  captureTurn(store,await hook('UserPromptSubmit',other),true);
  insert('u2','user',clock+100,'question',{},'s','other');
  insert('a2','assistant',clock+110,'answer',{parentID:'u2'},'s','other');
  captureTurn(store,await hook('Stop',other),true);
  const messages=store.rows('SELECT message FROM traces ORDER BY id').map(r=>JSON.parse(String(r.message)));
  assert.equal(store.rows('SELECT id FROM turns').length,2);
  assert.deepEqual(messages.map(m=>[m.content,m.chat_time]),[
    ['question',undefined],['answer',iso(clock+10)],['question',iso(clock+100)],['answer',iso(clock+110)],
  ]);
});

test('ZCode ignores injected callbacks, discarded branches, and text from unmatched parts',async t=>{
  const {project,clock,insert,db}=fixture(t);
  insert('u','user',clock,'question');
  insert('pending','assistant',clock+5,'answer',{finish:undefined});
  assert.equal((await project('Stop')).find(m=>m?.role==='assistant')?.chat_time,undefined);
  insert('a','assistant',clock+10,'answer',{finish:'tool-calls'});
  insert('b','assistant',clock+20,'answer');
  db.prepare("UPDATE part SET session_id='other' WHERE message_id='b'").run();
  assert.equal((await project('Stop')).find(m=>m?.role==='assistant')?.chat_time,undefined);
  assert.deepEqual((await project('UserPromptSubmit',{isMeta:true})).filter(Boolean),[]);
});

test('ZCode does not guess missing time.created from other clocks or use an ambiguous real user',async t=>{
  const {project,clock,insert}=fixture(t);
  insert('u','user',clock,'question',{time:{completed:clock+1}});
  insert('a','assistant',clock+2,'answer',{time:{updated:clock+3}});
  assert.deepEqual((await project('UserPromptSubmit')).map(m=>m?.chat_time),[undefined]);
  assert.deepEqual((await project('Stop')).map(m=>m?.chat_time),[undefined]);
  insert('u2','user',clock+5,'question');
  assert.deepEqual((await project('UserPromptSubmit')).map(m=>m?.chat_time),[undefined]);
});

test('ZCode Hook-only retries keep their callback identity without treating the callback clock as chat time',async t=>{
  const {hook}=fixture(t);
  const stop=async (extra:object={})=>{
    const event=await hook('Stop',{turnId:undefined,transcript_path:undefined,...extra});
    assert.equal(event.records!.length,1);
    const row=event.records![0]!;
    const message=normalizeTaskTrace('zcode',row)?.message;
    assert.deepEqual([message?.role,message?.content,message?.chat_time],['assistant','answer',undefined]);
    return row.sourceId;
  };
  assert.equal(await stop(),await stop());
  assert.equal(await stop({messageId:'a'}),await stop({messageId:'a'}));
  assert.notEqual(await stop({messageId:'a'}),await stop({messageId:'b'}));
});

test('ZCode preserves distinct native message IDs even if the same turn repeats an identical reply',async t=>{
  const {hook}=fixture(t);
  const reply=async (message_id:string)=>(await hook('Stop',{message_id,transcript_path:undefined})).records![0]!.sourceId;
  assert.equal(await reply('a'),await reply('a'));
  assert.notEqual(await reply('a'),await reply('b'));
});

test('ZCode an anonymous export is folded only for the exact current callback',async t=>{
  const {hook}=fixture(t);
  const event=await hook('Stop',{last_assistant_message:'another answer'});
  assert.equal(event.records!.length,2);
  assert.equal(event.records![1]!.message?.content,'another answer');
});

test('ZCode different Hook event IDs do not break Stop recovery of the anchored user time',async t=>{
  const {insert,clock,store,hook}=fixture(t);
  captureTurn(store,await hook('UserPromptSubmit',{event_id:'submitted'}),true);
  insert('u','user',clock,'question');
  insert('a','assistant',clock+100,'answer');
  captureTurn(store,await hook('Stop',{event_id:'finished'}),true);
  const rows=store.rows('SELECT message FROM traces ORDER BY id');
  assert.deepEqual(rows.map(r=>JSON.parse(String(r.message)).chat_time),[iso(clock),iso(clock+100)]);
});

test('ZCode explicit message ID must agree with the native answer before inheriting its time',async t=>{
  const {insert,clock,project}=fixture(t);
  insert('u','user',clock,'question');
  insert('a','assistant',clock+10,'answer');
  const answer=async (message_id:string)=>(await project('Stop',{message_id})).find(m=>m?.role==='assistant');
  assert.equal((await answer('a'))?.chat_time,iso(clock+10));
  assert.equal((await answer('other'))?.chat_time,undefined);
});

test('ZCode Hook-only submissions inherit the public prompt key and do not open a second historical turn',async t=>{
  const {hook,store}=fixture(t);
  const extra={turnId:undefined,transcript_path:undefined};
  const submit=await hook('UserPromptSubmit',extra);
  assert.equal(submit.records![0]!.nativeTurnId,submit.turnKey);
  captureTurn(store,submit,true);
  captureTurn(store,await hook('Stop',extra),true);
  assert.equal(store.rows('SELECT id FROM turns').length,1);
  assert.deepEqual(store.rows('SELECT message FROM traces ORDER BY id').map(r=>JSON.parse(String(r.message)).role),['user','assistant']);
});
