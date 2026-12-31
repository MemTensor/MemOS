import assert from 'node:assert/strict';
import { test, type TestContext } from 'node:test';
import { mkdtemp, readdir, rm, writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { tmpdir } from 'node:os';
import { normalizeHook, processHook } from '../../src/adapters/_shared/hooks.ts';
import { stageCapture, recoverCaptures } from '../../src/adapters/_shared/capture-inbox.ts';
import { captureTurn } from '../../src/storage/turn-capture.ts';
import { Store, configureAgent } from '../helpers/configured-service.ts';
import type { AgentEvent, Message } from '../../src/adapters/types.ts';

async function fixture(t: TestContext, agent: string) {
 const cwd=await mkdtemp(join(tmpdir(),'pm-mirrors-')), store=new Store(':memory:');
 t.after(async()=>{store.close();await rm(cwd,{recursive:true,force:true});});
 store.bindProject('demo',cwd,'space','https://fixture.invalid',agent);
 const transcript_path=join(cwd,'main.jsonl');
 const time=new Date(Date.now()+2000).toISOString();
 const write=(rows:object[])=>writeFile(transcript_path,rows.map(row=>JSON.stringify(row)+'\n').join(''));
 const input=(hook_event_name:string, extra:object={})=>({cwd,session_id:'main',transcript_path,hook_event_name,...extra});
 const send=async(name:string,extra:object={})=>{
  const event=await normalizeHook(agent,input(name,extra));
  captureTurn(store,event,true);
  return event;
 };
 const messages=()=>store.rows('SELECT message FROM traces ORDER BY id').map(row=>JSON.parse(String(row.message)) as Message);
 const turns=()=>store.rows('SELECT * FROM turns');
 return {cwd,store,write,input,send,messages,turns,time};
}

for(const agent of ['qwen-code','factory-droid','codebuddy-cli','deepagents-dcode']) {
 for(const early of [true,false]) test(agent+' captures two identical turns exactly once, transcript '+(early?'first':'late'),async t=>{
  const {store,write,send,messages,turns,time}=await fixture(t,agent);
  const rows:object[]=[];
  for(const n of [1,2]){
   const p='p'+n,u='u'+n,a='a'+n;
   const key=agent==='factory-droid'?{message_id:u}:agent==='codebuddy-cli'?{generation_id:p}:{prompt_id:p};
   const user=agent==='qwen-code' ? {uuid:u,type:'user',provenance:'real_user',promptId:p,sessionId:'main',timestamp:time,
      systemPayload:{displayText:'repeat',hookContext:'context'},message:{role:'user',parts:[{text:'repeat'},{text:'<qwen:user-prompt-submit-context>\ncontext\n</qwen:user-prompt-submit-context>'}]}}
    :agent==='codebuddy-cli'?{id:u,type:'message',role:'user',content:'repeat',timestamp:time,providerData:{conversationRequestId:p}}
    :agent==='factory-droid'?{type:'message',id:u,timestamp:time,message:{role:'user',content:'repeat',interactionMode:'auto'}}
    :{schema_version:1,thread_id:'main',sequence:2*n-2,record_id:u,role:'user',content:'repeat'};
   const answer=agent==='qwen-code'?{uuid:a,type:'assistant',timestamp:time,message:{role:'model',parts:[{text:'ok'}]}}
    :agent==='codebuddy-cli'?{id:a,type:'message',role:'assistant',content:'ok',timestamp:time,providerData:{conversationRequestId:p}}
    :agent==='factory-droid'?{type:'message',id:a,parentId:u,timestamp:time,message:{role:'assistant',content:'ok'}}
    :{schema_version:1,thread_id:'main',sequence:2*n-1,record_id:a,message_id:a,role:'assistant',content:[{type:'text',text:'ok'}]};
   if(agent==='factory-droid') rows.push(
    {type:'message',id:'notice'+n,message:{role:'user',content:'notice',visibility:'user_only',systemNotice:true}},
    {type:'message',id:'tools'+n,message:{role:'user',visibility:'llm_only',content:[
     {type:'text',text:'<system-reminder>Unified tool catalog: test</system-reminder>'},
     {type:'text',text:'<system-reminder>Available skills</system-reminder>'}]}},
    {type:'message',id:'ctx'+n,message:{role:'user',visibility:'llm_only',content:[{type:'text',text:'<memos-usage-guidance>injected</memos-usage-guidance>'}]}});
   rows.push(user);
   if(early) await write(rows);
   await send('UserPromptSubmit',{...key,prompt:'repeat'});
   if(agent==='qwen-code'){
    await send('MessageDisplay',{...key,displayed_text:'partial',message_id:a,is_final:false});
    rows.push({type:'system',provenance:'system',subtype:'permission_context_snapshot',message:{role:'user',parts:[{text:'permissions'}]}});
   }
   rows.push(answer);await write(rows);
   const stop=agent==='factory-droid'?{message_id:a}:{...key,last_assistant_message:agent==='deepagents-dcode'?"[{'type': 'text', 'text': 'ok'}]":'ok'};
   await send('Stop',stop);await send('Stop',stop);
  }
  assert.deepEqual(messages().map(m=>m.role),['user','assistant','user','assistant']);
  assert.deepEqual(messages().map(m=>m.chat_time),Array(4).fill(agent==='deepagents-dcode'?undefined:time));
  assert.equal(turns().length,2);
  assert.ok(turns().every(r=>r.completedAt));
  assert.deepEqual(store.batches().map(b=>b.messages.map(m=>m.content)),[['repeat','ok'],['repeat','ok']]);
 });
}

test('a late native reply recovers through the inbox without replaying retrieval or the Stop summary',async t=>{
 const agent='codebuddy-cli';
 const {store,cwd,send,write,time,messages,turns}=await fixture(t,agent);
 configureAgent(cwd,agent);
 const u={role:'user',id:'u',timestamp:time,content:'question',providerData:{conversationRequestId:'p'}};
 await write([u]);
 await send('UserPromptSubmit',{generation_id:'p',prompt:'question'});
 const stop=await send('Stop',{generation_id:'p',last_assistant_message:'summary'});
 assert.deepEqual(messages().map(m=>m.content),['question']);
 assert.equal(store.batches().length,0);
 const dir=join(cwd,'data');
 await stageCapture(stop,dir,cwd);
 await write([u,...['a','b'].map(id=>({role:'assistant',id,timestamp:time,content:'same',providerData:{conversationRequestId:'p'}}))]);
 const replay=()=>recoverCaptures(dir,cwd,async event=>!!captureTurn(store,event,false),e=>{throw e;},Date.now()+60000);
 await replay();await replay();
 assert.deepEqual(messages().map(m=>m.content),['question','same','same']);
 assert.equal(turns().length,1);
 assert.equal(store.row('SELECT captureStatus FROM local_turn_state')?.captureStatus,'complete');
});

test('a native prompt can be pending while the original prompt drives immediate retrieval',async t=>{
 const {input}=await fixture(t,'qwen-code');
 const events:AgentEvent[]=[];
 await processHook('qwen-code',input('UserPromptSubmit',{prompt_id:'p',prompt:'question'}),{request:async event=>{
  events.push(event);return {sessionId:'s',conversationId:'t',overview:'',context:''};
 }});
 assert.equal(events[0]?.userInput,'question');
 assert.equal(events[0]?.records?.filter(r=>r.message).length,0);
});

test('Grok wrapped prompt, native final reply and Stop represent a single exchange',async t=>{
 const {send,write,messages,store}=await fixture(t,'grok-build');
 await send('UserPromptSubmit',{promptId:'p',prompt:'test',transcript_path:undefined});
 await write([{role:'user',message:{content:[{type:'text',text:'<user_query>\ntest\n</user_query>'}]}},
  {role:'assistant',message:{content:[{type:'text',text:'done'}]}}]);
 await send('Stop',{promptId:'p',lastAssistantMessage:'done'});
 await send('Stop',{promptId:'p',lastAssistantMessage:'done'});
 assert.deepEqual(messages().map(m=>m.role),['user','assistant']);
 assert.deepEqual(store.batches()[0]?.messages.map(m=>m.content),['test','done']);
});

test('a stale or partial transcript cannot replace an unrelated callback',async t=>{
 const {send,write,time,messages}=await fixture(t,'trae');
 await send('UserPromptSubmit',{turn_id:'current',prompt:'question'});
 await write([{turn_id:'previous',role:'assistant',content:'answer',timestamp:time}]);
 await send('Stop',{turn_id:'current',last_assistant_message:'answer'});
 assert.equal(messages().filter(m=>m.role==='assistant').length,2);
});

test('Grok rereading a previous wrapped exchange cannot reimport the prompt under a historical key',async t=>{
 const {send,write,messages,turns}=await fixture(t,'grok-build');
 const records:object[]=[];
 for(const promptId of ['one','two']){
  await send('UserPromptSubmit',{promptId,prompt:'repeat',transcript_path:undefined});
  records.push({role:'user',message:{content:[{type:'text',text:'<user_query>repeat</user_query>'}]}},
    {role:'assistant',message:{content:[{type:'text',text:'ok'}]}});
  await write(records);
  await send('Stop',{promptId,lastAssistantMessage:'ok'});
 }
 assert.deepEqual(messages().map(m=>m.role),['user','assistant','user','assistant']);
 assert.equal(turns().length,2);
});

for(const agent of ['trae','zcode','devin-cli','factory-droid','qwen-code','deepagents-dcode','codebuddy-cli','grok-build']){
 test(agent+' preserves hook-only clients and separate repeated turns',async t=>{
  const {send,messages,turns}=await fixture(t,agent);
  for(const turn_id of ['one','two']){
   const extra={turn_id,transcript_path:undefined};
   await send('UserPromptSubmit',{...extra,prompt:'repeat'});
   await send('Stop',{...extra,last_assistant_message:'same'});
  }
  assert.deepEqual(messages().map(m=>m.content),['repeat','same','repeat','same']);
  assert.equal(turns().length,2);
 });
}

for(const agent of ['trae','devin-cli','zcode','grok-build','codebuddy-cli','qwen-code','deepagents-dcode']){
 test(agent+' matches a native submission only with the same explicit turn and identity',async t=>{
  const {send,write,messages,time,turns}=await fixture(t,agent);
  const row={type:'message',role:'user',turn_id:'t',id:'u',content:'repeat',timestamp:time};
  await write([row]);
  await send('UserPromptSubmit',{turn_id:'t',message_id:'u',prompt:'repeat'});
  await write([row,{role:'assistant',turn_id:'t',id:'a',content:'ok',timestamp:time}]);
  await send('Stop',{turn_id:'t',message_id:'a',last_assistant_message:'ok'});
  assert.deepEqual(messages().map(m=>m.role),['user','assistant']);
  assert.equal(turns().length,1);
 });
}

test('mixed callback with distinct native identities preserves two equal replies and a quoted context tag',async t=>{
 const {send,write,messages,time}=await fixture(t,'trae');
 const prompt='<qwen:user-prompt-submit-context>example</qwen:user-prompt-submit-context>';
 await send('UserPromptSubmit',{turn_id:'p',prompt});
 await write([{role:'assistant',id:'a',turn_id:'p',timestamp:time,content:'equal'}]);
 await send('Stop',{turn_id:'p',message_id:'b',last_assistant_message:'equal'});
 assert.deepEqual(messages().map(m=>m.content),[prompt,'equal','equal']);
});

test('Qwen keeps deliberately quoted context and does not merge distinct text blocks',async t=>{
 const {send,write,messages,time}=await fixture(t,'qwen-code');
 const text='<qwen:user-prompt-submit-context>\nexample\n</qwen:user-prompt-submit-context>';
 await write([{uuid:'user',type:'user',promptId:'p',provenance:'real_user',timestamp:time,
   message:{role:'user',parts:[{text},{text}]}},
   {uuid:'a',type:'assistant',timestamp:time,message:{role:'model',parts:[{text:'ok'},{text:'ok'}]}}]);
 await send('Stop',{prompt_id:'p',last_assistant_message:'ok'});
 assert.deepEqual(messages().map(m=>m.content),[text,text,'ok','ok']);
 assert.equal(new Set(messages().map(m=>m.id)).size,4);
});

test('a late Stop receipt for one turn cannot finalize the next prompt',async t=>{
 const agent='codebuddy-cli';
 const {store,cwd,send,write,time,messages}=await fixture(t,agent);
 configureAgent(cwd,agent);
 const u={role:'user',id:'u',timestamp:time,content:'question',providerData:{conversationRequestId:'p'}};
 await write([u]);await send('UserPromptSubmit',{generation_id:'p',prompt:'question'});
 const stop=await send('Stop',{generation_id:'p',last_assistant_message:'answer'});
 const dir=join(cwd,'data');await stageCapture(stop,dir,cwd);
 const u2={...u,id:'b',providerData:{conversationRequestId:'next'}};
 await write([u,{...u,id:'a',role:'assistant',content:'answer'},u2]);
 await send('UserPromptSubmit',{generation_id:'next',prompt:'question'});
 await recoverCaptures(dir,cwd,async event=>!!captureTurn(store,event,false),e=>{throw e;},Date.now()+60000);
 assert.equal(store.row("SELECT completedAt FROM turns WHERE nativeKey='next'")?.completedAt,null);
 assert.deepEqual(messages().map(m=>m.content),['question','answer','question']);
});

test('an older Stop cannot close a newer live turn present in the same native snapshot',async t=>{
 const {send,write,time,store}=await fixture(t,'codebuddy-cli');
 const row=(id:string,role:string,p:string)=>({id,role,content:id,timestamp:time,providerData:{conversationRequestId:p}});
 const first=[row('u','user','one'),row('a','assistant','one')];
 await write(first.slice(0,1));await send('UserPromptSubmit',{generation_id:'one',prompt:'u'});
 await write([...first,row('v','user','two')]);
 await send('UserPromptSubmit',{generation_id:'two',prompt:'v'});
 await send('Stop',{generation_id:'one',last_assistant_message:'a'});
 assert.equal(store.row("SELECT completedAt FROM turns WHERE nativeKey='two'")?.completedAt,null);
});

test('a different native ID defeats equal text when the callback precedes the transcript',async t=>{
 const {send,write,messages,time}=await fixture(t,'devin-cli');
 await send('UserPromptSubmit',{prompt_id:'p',message_id:'one',prompt:'question',transcript_path:undefined});
 await write([{role:'user',id:'two',prompt_id:'p',content:'question',timestamp:time},
   {role:'assistant',id:'a',prompt_id:'p',content:'ok',timestamp:time}]);
 await send('Stop',{prompt_id:'p',last_assistant_message:'ok'});
 assert.deepEqual(messages().map(m=>m.role),['user','user','assistant']);
});

test('a native dcode turn can finish writing after both callbacks and survive restart',async t=>{
 const agent='deepagents-dcode';
 const {store,send,write,cwd,messages,turns}=await fixture(t,agent);
 configureAgent(cwd,agent);
 const dir=join(cwd,'data');
 for(const event of [await send('UserPromptSubmit',{prompt_id:'p',prompt:'q'}),await send('Stop',{prompt_id:'p',last_assistant_message:'a'})]){
  await stageCapture(event,dir,cwd);
 }
 await write([{schema_version:1,sequence:0,thread_id:'main',record_id:'u',role:'user',content:'q'},
  {schema_version:1,sequence:1,thread_id:'main',record_id:'a',role:'assistant',content:'a'}]);
 await recoverCaptures(dir,cwd,async e=>!!captureTurn(store,e,false),e=>{throw e;},Date.now()+60000);
 assert.deepEqual(messages().map(m=>m.content),['q','a']);
 assert.equal(turns().length,1);
 assert.deepEqual(await readdir(join(dir,'capture-inbox')),[]);
});

test('a second explicit native session cannot be ingested through a reused locator',async t=>{
 const {send,write,messages}=await fixture(t,'codebuddy-cli');
 await write([{sessionId:'other',type:'message',id:'u',role:'user',content:'foreign',providerData:{conversationRequestId:'p'}}]);
 await assert.rejects(send('Stop',{generation_id:'p'}),/session mismatch/);
 assert.equal(messages().length,0);
});

test('reopening the database and rereading the grown log recovers only the anchored dcode exchange',async t=>{
 const agent='deepagents-dcode',cwd=await mkdtemp(join(tmpdir(),'pm-reopen-'));
 const dir=join(cwd,'data'),file=join(cwd,'memory.sqlite'),transcript_path=join(cwd,'main.jsonl');
 let store=new Store(file,undefined,cwd);
 t.after(async()=>{store.close();await rm(cwd,{recursive:true,force:true});});
 store.bindProject('demo',cwd,'space','https://fixture.invalid',agent);
 const rows=['question','first answer','next question','next answer'].map((content,sequence)=>({
  thread_id:'main',schema_version:1,role:sequence%2?'assistant':'user',sequence,content,record_id:'r'+sequence,
 }));
 const write=(count:number)=>writeFile(transcript_path,rows.slice(0,count).map(r=>JSON.stringify(r)+'\n').join(''));
 const input={cwd,transcript_path,session_id:'main',prompt_id:'one'};
 await write(1);
 captureTurn(store,await normalizeHook(agent,{...input,hook_event_name:'UserPromptSubmit',prompt:'question'}),true);
 const stop=await normalizeHook(agent,{...input,hook_event_name:'Stop',last_assistant_message:'first answer'});
 await stageCapture(stop,dir,cwd);
 captureTurn(store,stop,true);
 store.close();
 await write(4);
 store=new Store(file,undefined,cwd);
 await recoverCaptures(dir,cwd,async e=>!!captureTurn(store,e,false),e=>{throw e;},Date.now()+60000);
 store.preparePendingUploads();
 assert.deepEqual(store.batches().map(b=>b.messages.map(m=>m.content)),[['question','first answer']]);
 assert.deepEqual(await readdir(join(dir,'capture-inbox')),[]);
});

test('Grok mixed-case hook names preserve identity across callbacks',async t=>{
 const {store,cwd,write,messages}=await fixture(t,'grok-build');
 const data={cwd,sessionId:'main',promptId:'p'};
 const send=async(fields:object)=>captureTurn(store,await normalizeHook('grok-build',{...data,...fields}),true);
 await send({hookEventName:'UserPromptSubmit',prompt:'repeat'});
 await write([{role:'user',message:{content:[{type:'text',text:'<user_query>repeat</user_query>'}]}},
  {role:'assistant',message:{content:[{type:'text',text:'ok'}]}}]);
 await send({hookEventName:'Stop',transcriptPath:join(cwd,'main.jsonl'),lastAssistantMessage:'ok'});
 assert.deepEqual(messages().map(m=>m.role),['user','assistant']);
});

for(const hookFirst of [true,false])test('mixed-source Stop and file keep one final reply, '+(hookFirst?'hook':'file')+' first',async t=>{
 const {send,write,time,messages,store}=await fixture(t,'devin-cli');
 const turn={prompt_id:'p'};
 const row=(id:string,role:string,content:string)=>({id,role,content,timestamp:time,...turn});
 const callback=()=>send('Stop',{...turn,transcript_path:undefined,message_id:'a',last_assistant_message:'result'});
 await send('UserPromptSubmit',{...turn,transcript_path:undefined,prompt:'q',message_id:'u'});
 if(hookFirst)await callback();
 await write([row('u','user','q'),row('a','assistant','result')]);
 await send('Stop',turn);
 if(!hookFirst)await callback();
 assert.deepEqual(messages().map(m=>m.content),['q','result']);
 assert.equal(store.batches().length,1);
 assert.deepEqual(store.batches()[0]!.messages.map(m=>m.content),['q','result']);
});

test('two native replies with equal text survive a delayed callback for the final message',async t=>{
 const {send,write,time,messages}=await fixture(t,'trae');
 await send('UserPromptSubmit',{turn_id:'p',prompt:'q',transcript_path:undefined});
 await write(['first','second'].map(id=>({id,turn_id:'p',role:'assistant',content:'same',timestamp:time})));
 await send('Stop',{turn_id:'p'});
 await send('Stop',{turn_id:'p',message_id:'second',last_assistant_message:'same',transcript_path:undefined});
 assert.deepEqual(messages().map(m=>m.content),['q','same','same']);
});

for(const first of ['hook','file'])test('Grok keeps native clocks and one final reply across a '+first+'-first Stop retry without message IDs',async t=>{
 const {send,write,messages,time,store}=await fixture(t,'grok-build');
 const hook={promptId:'p',transcript_path:undefined};
 await send('UserPromptSubmit',{...hook,prompt:'q'});
 const stop=()=>send('Stop',{...hook,lastAssistantMessage:'done'});
 if(first==='hook')await stop();
 await write([{role:'user',timestamp:time,message:{content:[{type:'text',text:'<user_query>q</user_query>'}]}},
   {role:'assistant',timestamp:time,message:{content:[{type:'text',text:'done'}]}}]);
 await send('Stop',{promptId:'p',lastAssistantMessage:'done'});
 if(first==='file')await stop();
 await send('Stop',{promptId:'p',lastAssistantMessage:'done'});
 assert.deepEqual(store.batches().map(b=>b.messages.map(m=>m.content)),[['q','done']]);
 assert.deepEqual(messages().map(m=>m.chat_time),[time,time]);
});

test('native message clocks survive a wrapped prompt even when the Hook arrived first',async t=>{
 const {send,write,messages,time}=await fixture(t,'grok-build');
 await send('UserPromptSubmit',{promptId:'p',prompt:'q',transcript_path:undefined});
 await write([{role:'user',timestamp:time,message:{content:[{type:'text',text:'<user_query>q</user_query>'}]}},
   {role:'assistant',content:'done',timestamp:time}]);
 await send('Stop',{promptId:'p',lastAssistantMessage:'done'});
 assert.deepEqual(messages().map(m=>[m.content,m.chat_time]),[['q',time],['done',time]]);
});

test('different user UUIDs cannot be merged via matching text during reconciliation',async t=>{
 const {send,write,messages,time}=await fixture(t,'trae');
 await send('UserPromptSubmit',{turn_id:'p',message_id:'u1',prompt:'repeat',transcript_path:undefined});
 await write([{role:'user',uuid:'u2',turn_id:'p',content:'repeat',timestamp:time},
  {role:'assistant',turn_id:'p',id:'a',content:'ok',timestamp:time}]);
 await send('Stop',{turn_id:'p',last_assistant_message:'ok'});
 assert.deepEqual(messages().map(m=>m.content),['repeat','repeat','ok']);
});

for(const same of [false,true])test('a delayed live DCode Stop follows its own persisted user, repeated content='+same,async t=>{
 const {send,write,store}=await fixture(t,'deepagents-dcode');
 const rows=['q1','a1',same?'q1':'q2',same?'a1':'a2'].map((content,sequence)=>({
  thread_id:'main',schema_version:1,role:sequence%2?'assistant':'user',sequence,content,record_id:'r'+sequence,
 }));
 await write(rows.slice(0,1));await send('UserPromptSubmit',{prompt_id:'one',prompt:'q1'});
 await write(rows.slice(0,3));await send('UserPromptSubmit',{prompt_id:'two',prompt:rows[2]!.content});
 await write(rows);
 await send('Stop',{prompt_id:'one',last_assistant_message:'a1'});
 assert.deepEqual(store.batches().map(b=>b.messages.map(m=>m.content)),[['q1','a1']]);
 await send('Stop',{prompt_id:'two',last_assistant_message:rows[3]!.content});
 assert.deepEqual(store.batches().map(b=>b.messages.map(m=>m.content)),[['q1','a1'],[rows[2]!.content,rows[3]!.content]]);
 assert.equal(store.rows('SELECT id FROM turns').length,2);
});

for(const tools of [false,true])test('CodeBuddy waits for native final text and releases exactly one recovered turn, with tools='+tools,async t=>{
 const agent='codebuddy-cli';
 const {store,cwd,send,write,time,turns}=await fixture(t,agent);
 configureAgent(cwd,agent);
 const base={timestamp:time,providerData:{conversationRequestId:'p'}};
 const user={...base,id:'u',type:'message',role:'user',content:'q'};
 const partial={...base,id:'a',type:'message',role:'assistant',content:'checking'};
 const rows=[user,partial,...(tools?[
  {...base,type:'function_call',id:'call',callId:'c',name:'find',arguments:'{}'},
  {...base,type:'function_call_result',id:'result',callId:'c',output:'found',status:'completed'}]:[])];
 await write([user]);await send('UserPromptSubmit',{generation_id:'p',prompt:'q'});
 await write(rows);
 const stop=await send('Stop',{generation_id:'p',last_assistant_message:'final'});
 const dir=join(cwd,'data');await stageCapture(stop,dir,cwd);
 const replay=()=>recoverCaptures(dir,cwd,async e=>!!captureTurn(store,e,false),e=>{throw e;},Date.now()+60000);
 await replay();store.preparePendingUploads();
 assert.equal(store.batches().length,0);
 assert.equal(turns()[0]!.completedAt,null);
 assert.equal((await readdir(join(dir,'capture-inbox'))).length,1);
 await write([...rows,{...partial,id:'b',content:'final'}]);await replay();await replay();
 store.preparePendingUploads();
 assert.deepEqual(store.batches().map(b=>b.messages.map(m=>m.content)),[tools?['q','checking','','found','final']:['q','checking','final']]);
 assert.deepEqual(await readdir(join(dir,'capture-inbox')),[]);
});


test('session shutdown and a second partial update cannot complete a pending CodeBuddy Stop',async t=>{
 const agent='codebuddy-cli';
 const {store,cwd,write,send,time,turns}=await fixture(t,agent);
 configureAgent(cwd,agent);
 const base={timestamp:time,providerData:{conversationRequestId:'p'}};
 const user={...base,id:'u',role:'user',content:'q'};
 const first={...base,id:'a',role:'assistant',content:'checking'};
 await write([user]);await send('UserPromptSubmit',{generation_id:'p',prompt:'q'});
 await write([user,first]);
 const stop=await send('Stop',{generation_id:'p',lastAssistantMessage:'done'});
 const dir=join(cwd,'data');
 await stageCapture(stop,dir,cwd);
 const replay=()=>recoverCaptures(dir,cwd,async e=>!!captureTurn(store,e,false),e=>{throw e;},Date.now()+60000);
 await send('SessionEnd',{generation_id:'p'});
 await send('SessionEnd');
 assert.equal(turns()[0]!.completedAt,null);
 const second={...first,id:'b',content:'still checking'};
 await write([user,first,second]);await replay();
 assert.equal(store.batches().length,0);
 await write([user,first,second,{...first,id:'c',content:'done'}]);await replay();
 store.preparePendingUploads();
 assert.deepEqual(store.batches().map(b=>b.messages.map(m=>m.content)),[['q','checking','still checking','done']]);
});

test('two native alternatives are never consumed by one unidentifiable callback',async t=>{
 const {send,write,messages,time}=await fixture(t,'trae');
 const turn={turn_id:'t',transcript_path:undefined};
 await send('UserPromptSubmit',{...turn,prompt:'q'});
 await write(['one','two'].map(id=>({id,role:'assistant',turn_id:'t',timestamp:time,content:'ok'})));
 await send('Stop',{turn_id:'t'});
 await send('Stop',{...turn,last_assistant_message:'ok'});
 assert.deepEqual(messages().map(m=>m.content),['q','ok','ok','ok']);
});

test('two independent, timed hook-only replies retain their IDs when text repeats',async t=>{
 const {send,messages,time}=await fixture(t,'trae');
 const turn={turn_id:'t',transcript_path:undefined};
 await send('UserPromptSubmit',{...turn,prompt:'q'});
 const stop=(timestamp:string)=>send('Stop',{...turn,timestamp,last_assistant_message:'ok'});
 await stop(time);await stop(time);await stop(new Date(Date.parse(time)+1).toISOString());
 assert.deepEqual(messages().map(m=>m.content),['q','ok','ok']);
});
