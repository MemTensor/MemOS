import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { normalizeHook } from '../../src/adapters/_shared/hooks.ts';
import { hasTaskContent, uploadMessages } from '../../src/adapters/_shared/message-content.ts';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { object } from '../../src/adapters/_shared/transcript.ts';

const base={session_id:'s',cwd:'/fixture'};
const tool={tool_use_id:'a',tool_name:'Read',tool_input:{path:'demo'}};
const time='2026-12-01T10:00:00.000Z';
const hook=(agent:string,name:string,row:Record<string,unknown>)=>normalizeHook(agent,{...base,...row},{event:name});
async function project(agent:string,name:string,row:Record<string,unknown>){
 const event=await hook(agent,name,row);
 return event.records!.flatMap(r=>{
  const message=normalizeTaskTrace(agent,r)?.message;
  return message&&hasTaskContent(message)?uploadMessages(message):[];
 });
}

test('task content and upload agree on tool-only blocks even with empty output',()=>{
 for(const type of ['custom_tool_call','custom_tool_call_output','toolResult']){
  const msg={role:'assistant',content:[{type,call_id:'a',name:'read',input:'',output:''}]};
  assert.equal(hasTaskContent(msg),true,type);
  assert.equal(uploadMessages(msg).length,1);
 }
});

test('post-only TRAE and ZCode preserve native identity without inventing a start time',async()=>{
 for(const agent of ['trae','zcode']){
  const messages=await project(agent,'PostToolUse',{...tool,tool_response:'',timestamp:time});
  assert.deepEqual(messages.map(m=>m.role),['assistant','tool']);
  assert.equal(object(messages[0].tool_calls![0]).id,'a');
  assert.equal(messages[0].chat_time,undefined);
  assert.equal(messages[1].chat_time,time);
  const pre=await hook(agent,'PreToolUse',tool),post=await hook(agent,'PostToolUse',tool);
  assert.equal(pre.records![0].sourceId,post.records![0].sourceId);
 }
 const failed=await project('zcode','PostToolUseFailure',{...tool,error:'failed',error_details:{code:'E_TEST',secret:'private'},is_interrupt:true});
 assert.match(String(failed[1].content),/is_interrupt.*true/);
 assert.match(String(failed[1].content),/E_TEST/);
 assert.doesNotMatch(String(failed[1].content),/private/);
});

test('Devin partial response and Droid child linkage keep distinct identities',async()=>{
 const messages=await project('devin-cli','PostToolUse',{prompt_id:'p',tool_response:{success:false,output:'partial',error:'failed'}});
 assert.equal(messages.length,1);
 assert.equal(messages[0].tool_call_id,undefined);
 for(const word of ['partial','failed','is_error'])assert.ok(messages[0].content.includes(word));
 for(const id of ['child1','child2']){
  const event=await hook('factory-droid','SubagentStop',{session_id:id,calling_session_id:'parent'});
  assert.equal(event.parentNativeSessionId,'parent');
  assert.equal(event.event,'turn-end');
 }
 assert.equal((await hook('factory-droid','SubagentStop',{task_name:'child'})).event,'trace-available');
});

test('Antigravity uses nested call ID and preserves failed, cancelled and continuing stops',async()=>{
 const input={stepIdx:5,toolCall:{id:'toolu_01',name:'read',args:{path:'file'}},result:'partial',error:'failure'};
 const messages=await project('antigravity-cli','PostToolUse',input);
 assert.equal(messages.at(-1)!.tool_call_id,'toolu_01');
 assert.match(String(messages.at(-1)!.content),/partial.*failure/);
 assert.equal(object((await hook('antigravity-cli','Stop',{terminationReason:'USER_CANCELED'})).raw).status,'cancelled');
 assert.equal(object((await hook('antigravity-cli','Stop',{terminationReason:'ERROR'})).raw).status,'failed');
 assert.equal((await hook('antigravity-cli','Stop',{fullyIdle:false})).event,'trace-available');
 assert.equal((await hook('antigravity-cli','Stop',{continuationActive:true})).event,'trace-available');
});

test('native transcript adapters preserve ordered calls and results without false user turns',async t=>{
 const dir=await mkdtemp(join(tmpdir(),'native-protocol-'));
 t.after(()=>rm(dir,{force:true,recursive:true}));
 const path=join(dir,'session.jsonl');
 const run=async(agent:string,rows:unknown[])=>{
  await writeFile(path,rows.map((r,i)=>JSON.stringify({id:'m'+i,timestamp:time,...object(r)})).join('\n'));
  return project(agent,'Stop',{transcript_path:path});
 };
 const qwen=await run('qwen-code',[
  {message:{role:'user',parts:[{text:'prompt'}]}},
  {message:{role:'model',parts:['a','b'].map(id=>({functionCall:{id,name:'read',args:{id}}}))}},
  {message:{role:'user',parts:['b','a'].map(id=>({functionResponse:{id,name:'read',response:{output:id}}}))}},
  {message:{role:'model',parts:[{text:'done'}]}}
 ]);
 assert.deepEqual(qwen.flatMap(m=>m.tool_calls??[]).map(c=>object(c).id),['a','b']);
 assert.deepEqual(qwen.filter(m=>m.role==='tool').map(m=>m.tool_call_id),['b','a']);
 assert.equal(qwen.filter(m=>m.role==='user').length,1);
 assert.equal(qwen.at(-1)?.content,'done');
 assert.ok(qwen.every(m=>m.chat_time===time));
 const grok=await run('grok-build',['pending','in_progress','completed','completed'].map((status,i)=>({update:{
  sessionUpdate:i?'tool_call_update':'tool_call',toolCallId:'a',title:'Read',status,rawOutput:i>=2?'done':undefined
 }})));
 assert.deepEqual(grok.map(m=>m.role),['assistant','tool']);
 assert.equal(grok[1].content,'done');
 const block={type:'tool_use',id:'abc',name:'read',input:{}};
 const snapshots=await run('grok-build',[[block],[block,{type:'text',text:'new text'}]].map(content=>({message:{role:'assistant',content}})));
 assert.equal(snapshots.flatMap(m=>m.tool_calls??[]).length,1);
 assert.ok(snapshots.some(m=>m.content==='new text'));
});

test('Qwen late multi-part file uses the same tool identities as the earlier callbacks',async t=>{
 const dir=await mkdtemp(join(tmpdir(),'qwen-late-'));
 t.after(()=>rm(dir,{force:true,recursive:true}));
 const path=join(dir,'session.jsonl');
 const seen=new Set<string>();
 for(const id of ['a','b']){
  const post=await hook('qwen-code','PostToolUse',{...tool,tool_use_id:id,tool_response:'ok'});
  for(const record of post.records!)seen.add(record.sourceId);
 }
 const rows=[
  {message:{role:'model',parts:['a','b'].map(id=>({functionCall:{id,name:'Read',args:{}}}))}},
  {message:{role:'user',parts:['b','a'].map(id=>({functionResponse:{id,response:{output:'ok'}}}))}}
 ];
 await writeFile(path,rows.map(r=>JSON.stringify(r)).join('\n'));
 const stop=await hook('qwen-code','Stop',{transcript_path:path});
 assert.equal(seen.size,4);
 assert.deepEqual(new Set(stop.records!.filter(r=>r.message).map(r=>r.sourceId)),seen);
});

test('Grok allows a native ID to be reused after a new user turn',async t=>{
 const dir=await mkdtemp(join(tmpdir(),'grok-turns-'));
 t.after(()=>rm(dir,{force:true,recursive:true}));
 const path=join(dir,'session.jsonl');
 const rows=['first','second'].flatMap(turn_id=>[
  {turn_id,message:{role:'user',content:turn_id}},
  {turn_id,message:{role:'assistant',content:[{type:'tool_use',id:'local',name:'read',input:{}}]}}
 ]);
 await writeFile(path,rows.map(r=>JSON.stringify(r)).join('\n'));
 const messages=await project('grok-build','Stop',{transcript_path:path});
 assert.equal(messages.flatMap(m=>m.tool_calls??[]).length,2);
});
