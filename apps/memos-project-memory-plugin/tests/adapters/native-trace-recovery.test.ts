import test from 'node:test';
import assert from 'node:assert/strict';
import {normalizeWorkBuddyRecord} from '../../src/adapters/workbuddy/normalize.ts';
import {createPlugin} from '../../src/adapters/opencode-v2/extension/index.ts';
import {captureRecords} from '../../src/adapters/opencode-v1/extension/capture.ts';
import type {AgentEvent} from '../../src/adapters/types.ts';

test('WorkBuddy source identity uses the session and native message ID independently of request ownership',()=>{
 const native=normalizeWorkBuddyRecord({sourceId:'row',raw:{type:'message',role:'user',id:'u',content:'hello',sessionId:'s',providerData:{conversationRequestId:'t'}}});
 assert.equal(native.sourceId,'workbuddy:s:message:u');
});
test('WorkBuddy split reminders leave only the original query and attachments',()=>{
 const text=(text:string)=>({type:'input_text',text});
 const reminder=(role:string)=>text(`<system-reminder data-role="${role}">HOST</system-reminder>`);
 const normalize=(content:unknown[])=>normalizeWorkBuddyRecord({sourceId:'row',raw:{type:'message',role:'user',content}});
 const query='  question\n<user_query>literal</user_query>  ', image={type:'input_image',image_url:'fixture'};
 const wrapped=text(`<user_query>${query}</user_query>`);
 for(const prefix of [[reminder('additional-data')],[reminder('user-context'),reminder('current-context'),reminder('additional-data')]]){
  const record=normalize([...prefix,wrapped,image]);
  assert.deepEqual(record.message?.content,[text(query),image]);
  assert.deepEqual(normalizeWorkBuddyRecord(record).message,record.message);
  assert.throws(()=>normalize([...prefix,text('<user_query>unfinished')]),/user_query/);
 }
 assert.deepEqual(normalize([wrapped,image]).message?.content,[wrapped,image]);
 assert.throws(()=>normalize([reminder('user-context'),text('unexpected'),wrapped]),/user_query/);
});
test('OpenCode v2 delivery, step, tool and text events reproduce database clocks and IDs',async()=>{
 const events:AgentEvent[]=[],hooks=new Map<string,any>();
 const t=1797322723651;
 let start!:()=>void;const ready=new Promise<void>(r=>start=r);
 async function* stream(){
  await ready;
  for(const [type,created,extra] of [
   ['inbox.delivered',t,{inboxID:'u'}],['step.started',t+100,{started:t+1}],
   ['tool.input.started',t+101,{id:'c',name:'read'}],['tool.called',t+102,{id:'c',input:{path:'file'}}],
   ['tool.success',t+103,{id:'c',content:[{type:'text',text:'result'}]}],
   ['step.ended',t+104,{}],['step.started',t+106,{assistantMessageID:'b',started:t+105}],
   ['text.ended',t+108,{assistantMessageID:'b',ordinal:0,text:'done'}],['execution.succeeded',t+109,{}],
  ] as const)yield {type:'session.'+type,created,data:{sessionID:'s',assistantMessageID:'a',...extra}};
 }
 const stop=await createPlugin(async event=>{events.push(event);return {sessionId:'s',conversationId:'u',overview:'',context:''};}).setup({
  location:{directory:'/project'},session:{async hook(name,fn){hooks.set(name,fn);return {async dispose(){}};}},event:{subscribe:stream}});
 await hooks.get('prompt')({sessionID:'s',messageID:'u',prompt:{text:'hello'}});start();await new Promise(r=>setImmediate(r));await stop();
 const rows=new Map(events.flatMap(e=>e.records??[]).map(r=>[r.sourceId,r.message]));
 const history=captureRecords({id:'a',role:'assistant'},[{type:'tool',id:'c',name:'read',state:{status:'completed',input:{path:'file'},content:[{type:'text',text:'result'}]},time:{created:t+101,ran:t+102,completed:t+103}}],'u');
 assert.equal(history.length,2);
 for(const row of history)assert.deepEqual(rows.get(row.sourceId),row.message);
 assert.deepEqual([...rows].map(([k,m])=>[k,m?.chat_time]),['message:u','tool-call:c','tool-result:c','message:b:text:0'].map((k,i)=>[k,new Date(t+[0,102,103,105][i]!).toISOString()]));
});

test('OpenCode v2 replay ignores private reasoning in inline text IDs',()=>{
 const content=[{type:'reasoning',text:'private'},{type:'text',text:'answer'}];
 const replay=captureRecords({id:'b',role:'assistant',content},content,'u');
 assert.deepEqual(replay.map(row=>row.sourceId),['message:b:text:0']);
 assert.equal(JSON.stringify(replay).includes('private'),false);
});
