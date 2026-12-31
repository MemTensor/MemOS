import test from 'node:test';
import assert from 'node:assert/strict';
import { normalizeTaskTrace } from '../../src/adapters/_shared/task-trace.ts';
import { filterUploadTraces } from '../../src/storage/upload-filter.ts';
import piExtension from '../../src/adapters/pi/extension/index.ts';
import type { AgentEvent, EventResult } from '../../src/adapters/types.ts';
import type { Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';

test('Pi consumes steer/followUp users as distinct turns and denies late tools from a previous turn',async()=>{
 const events:AgentEvent[]=[],callbacks=new Map<string,Function>(),entries:any[]=[],spawns:any[]=[];let bash:any;
 const send=Object.assign(async(event:AgentEvent)=>{events.push(event);return {sessionId:'local',conversationId:event.turnKey??null,context:'',overview:'',retrieval:{status:'FOUND',content:`MEMORY:${event.turnKey}`}}as EventResult;},
  {activation:async()=>true,createContext:async(identity:any)=>({createContext:identity.event==='turn-start'?`token:${identity.turnKey}`:''})})as Send;
 const factory=(cwd:string,options:any={})=>({name:'bash',label:'bash',description:'bash',parameters:{},execute:async(_id:string,params:any)=>{spawns.push(options.spawnHook({command:params.command,cwd,env:{PATH:'/bin'}}));return {content:[]};}});
 await piExtension({on(name,callback){callbacks.set(name,callback);},registerTool(tool:any){bash=tool;}},send,factory);
 const ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 'session',getEntries:()=>entries,getBranch:()=>entries}};
 const user=(id:string,time:number)=>({id,type:'message',message:{role:'user',content:[{type:'text',text:'same question'}],timestamp:time}});
 const assistant=(id:string,call:string)=>({id,type:'message',message:{role:'assistant',content:[{type:'toolCall',name:'bash',id:call}],timestamp:5000}});
 await callbacks.get('input')!({source:'interactive',text:'same question'},ctx);await callbacks.get('before_agent_start')!({},ctx);
 entries.push(user('first',1000),assistant('first-answer','old-call'));
 await callbacks.get('context')?.({messages:entries.map(entry=>entry.message)},ctx);
 await callbacks.get('tool_call')!({toolName:'bash',toolCallId:'old-call'},ctx);
 // Arrival order differs from delivery order. Identity follows real user entries,
 // never text equality, a single pending input slot, or their enqueue timestamps.
 await callbacks.get('input')!({source:'interactive',text:'same question',streamingBehavior:'followUp'},ctx);
 await callbacks.get('input')!({source:'interactive',text:'same question',streamingBehavior:'steer'},ctx);
 entries.push(user('steered',3000));
 const steered=await callbacks.get('context')?.({messages:entries.map(entry=>entry.message)},ctx);
 entries.push(assistant('steered-answer','new-call'));
 await callbacks.get('tool_call')!({toolName:'bash',toolCallId:'new-call'},ctx);
 await bash.execute('old-call',{command:'memos search q'},undefined,undefined,ctx);
 await bash.execute('new-call',{command:'memos search q'},undefined,undefined,ctx);
 assert.equal(spawns[0].env.MEMOS_PM_BIND_CONTEXT,'');
 assert.equal(spawns[1].env.MEMOS_PM_BIND_CONTEXT,'token:steered');
 assert.ok(JSON.stringify(steered).includes('MEMORY:steered'));
 entries.push(user('followed-up',2000));await callbacks.get('context')?.({messages:entries.map(entry=>entry.message)},ctx);
 entries.push(assistant('follow-up-answer','follow-up-call'));
 await callbacks.get('tool_call')!({toolName:'bash',toolCallId:'follow-up-call'},ctx);await bash.execute('follow-up-call',{command:'memos search q'},undefined,undefined,ctx);
 assert.equal(spawns[2].env.MEMOS_PM_BIND_CONTEXT,'token:followed-up');
 const starts=events.filter(event=>event.event==='turn-start');assert.equal(starts.length,3);
 assert.deepEqual(starts.map(event=>event.userInput),['same question','same question','same question']);
 assert.equal(new Set(starts.map(event=>event.turnKey)).size,3);
 const users=events.flatMap(event=>event.records??[]).filter(record=>record.message?.role==='user');
 assert.equal(new Set(users.map(record=>record.nativeTurnId)).size,3);
 entries.push(user('cancelled-before-model',4000));await callbacks.get('agent_settled')!({},ctx);
 assert.equal(events.filter(event=>event.event==='turn-end').at(-1)!.turnKey,'cancelled-before-model');
});

test('Pi removes its old recall carrier when a queued turn cannot be prepared',async()=>{
 const callbacks=new Map<string,Function>(),entries:any[]=[];
 const send=Object.assign(async(event:AgentEvent)=>{
  if(event.event==='turn-start'&&event.turnKey==='queued')throw new Error('fixture unavailable');
  return {sessionId:'local',conversationId:event.turnKey??null,context:'',overview:'',retrieval:{status:'FOUND',content:'OLD_RECALL'}}as EventResult;
 },{activation:async()=>true,createContext:async(identity:any)=>({createContext:identity.event==='turn-start'?'private-token':''})})as Send;
 await piExtension({on(name,callback){callbacks.set(name,callback);}},send);
 const ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 'session',getEntries:()=>entries,getBranch:()=>entries}};
 await callbacks.get('input')!({source:'interactive',text:'first'},ctx);const first=await callbacks.get('before_agent_start')!({},ctx);
 entries.push({id:'initial',type:'message',message:{role:'user',content:'first',timestamp:1000}});
 await callbacks.get('context')!({messages:entries.map(entry=>entry.message)},ctx);
 entries.push({id:'queued',type:'message',message:{role:'user',content:'next',timestamp:2000}});
 const result=await callbacks.get('context')!({messages:[...entries.map(entry=>entry.message),{role:'custom',...first.message}]},ctx);
 assert.doesNotMatch(JSON.stringify(result),/OLD_RECALL/);
});

test('Pi can reuse a provider tool-call ID in a later ordinary user turn',async()=>{
 const callbacks=new Map<string,Function>(),entries:any[]=[],contexts:string[]=[];let bash:any;
 const send=Object.assign(async(event:AgentEvent)=>({sessionId:'local',conversationId:event.turnKey??null,context:'',overview:'',retrieval:{status:'EMPTY',content:''}}as EventResult),
  {activation:async()=>true,createContext:async(identity:any)=>({createContext:identity.event==='turn-start'?`token:${identity.turnKey}`:''})})as Send;
 const factory=(cwd:string,options:any={})=>({name:'bash',execute:async(_id:string,params:any)=>{contexts.push(options.spawnHook({cwd,command:params.command,env:{}}).env.MEMOS_PM_BIND_CONTEXT);return {content:[]};}});
 await piExtension({on(name,callback){callbacks.set(name,callback);},registerTool(tool:any){bash=tool;}},send,factory);
 const ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 'session',getEntries:()=>entries,getBranch:()=>entries}};
 for(const id of ['one','two']){
  await callbacks.get('input')!({source:'interactive',text:'same question'},ctx);await callbacks.get('before_agent_start')!({},ctx);
  entries.push({id:`user-${id}`,type:'message',message:{role:'user',content:'same question',timestamp:1000}},
   {id:`assistant-${id}`,type:'message',message:{role:'assistant',content:[{type:'toolCall',id:'same-call',name:'bash'}],timestamp:2000}});
  await callbacks.get('tool_call')!({toolName:'bash',toolCallId:'same-call'},ctx);await bash.execute('same-call',{command:'memos search q'},undefined,undefined,ctx);
  await callbacks.get('agent_settled')!({},ctx);
 }
 assert.ok(contexts.every(Boolean));assert.notEqual(contexts[0],contexts[1]);
});

test('Pi never routes a current-branch tool through a later abandoned branch',async()=>{
 const callbacks=new Map<string,Function>(),entries:any[]=[],spawns:string[]=[];let branch:any[]=[],bash:any;
 const send=Object.assign(async(event:AgentEvent)=>({sessionId:'local',conversationId:event.turnKey??null,context:'',overview:'',retrieval:{status:'EMPTY',content:''}}as EventResult),
  {activation:async()=>true,createContext:async(identity:any)=>({createContext:identity.event==='turn-start'?`token:${identity.turnKey}`:''})})as Send;
 const factory=(cwd:string,options:any={})=>({name:'bash',execute:async()=>{spawns.push(options.spawnHook({cwd,command:'pwd',env:{}}).env.MEMOS_PM_BIND_CONTEXT);return {content:[]};}});
 await piExtension({on(name,callback){callbacks.set(name,callback);},registerTool(tool:any){bash=tool;}},send,factory);
 const ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 'session',getEntries:()=>entries,getBranch:()=>branch}};
 const branches:any[][]=[];
 for(const id of ['A','B']){
  await callbacks.get('input')!({source:'interactive',text:'same question'},ctx);await callbacks.get('before_agent_start')!({},ctx);
  branch=[{id:`user-${id}`,type:'message',message:{role:'user',content:'same question',timestamp:1000}},
   {id:`assistant-${id}`,type:'message',message:{role:'assistant',content:[{type:'toolCall',id:'same-call',name:'bash'}],timestamp:2000}}];entries.push(...branch);branches.push(branch);
  await callbacks.get('tool_call')!({toolName:'bash',toolCallId:'same-call'},ctx);await bash.execute('same-call',{},undefined,undefined,ctx);
 }
 branch=branches[0];await callbacks.get('tool_call')!({toolName:'bash',toolCallId:'same-call'},ctx);await bash.execute('same-call',{},undefined,undefined,ctx);
 assert.ok(spawns[0]&&spawns[1]);assert.equal(spawns[2],'');
});

test('Pi persists nested execution pairs exactly once under a known parent, preserving failure and host times',async()=>{
 const callbacks=new Map<string,Function>(),events:AgentEvent[]=[],entries:any[]=[];
 const send:Send=async event=>{events.push(event);return {sessionId:'local',conversationId:event.turnKey??null,context:'',overview:''};};
 await piExtension({on(name,callback){callbacks.set(name,callback);}},send);
 const ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 's',getEntries:()=>entries,getBranch:()=>entries}};
 const emit=(name:string,data:any)=>callbacks.get(name)!({type:name,...data},ctx);
 await emit('session_start',{});
 entries.push({id:'u',type:'message',message:{role:'user',content:'q',timestamp:1767000000000}},
  {id:'m',type:'message',message:{role:'assistant',content:[{type:'toolCall',name:'parent',id:'p',arguments:{}}],timestamp:1767000000001}});
 const parent={toolCallId:'p',toolName:'parent',args:{}};
 await emit('tool_call',parent);await emit('tool_execution_start',parent);
 for(const id of ['nested','failed','unowned']){
  const child={toolName:'read',toolCallId:id,parentToolCallId:id==='unowned'?'missing':'p'};
  const start={...child,args:{path:id},timestamp:1767000000002};
  const end={...child,result:{content:[{type:'text',text:'response-'+id}]},isError:id==='failed'};
  await emit('tool_execution_start',start);await emit('tool_execution_start',start);
  await emit('tool_call',child);
  await emit('tool_execution_end',end);await emit('tool_execution_end',end);
 }
 await emit('tool_execution_end',{...parent,result:{content:[]},isError:false});
 entries.push({id:'parent-result',type:'message',message:{role:'toolResult',toolCallId:'p',content:'ok',timestamp:1767000000003}});
 await emit('agent_settled',{aborted:false});
 const records=events.flatMap(e=>e.records??[]);
 const local=records.map(r=>normalizeTaskTrace('pi',r)!);
 const children=local.filter(r=>r.message?.parentToolCallId==='p');
 assert.equal(children.length,4);
 assert.equal(new Set(children.map(r=>r.sourceId)).size,4);
 for(const id of ['nested','failed']){
  const result=children.find(r=>r.message!.tool_call_id===id)!;
  assert.equal(Boolean(result.message!.isError),id==='failed');
  assert.match(JSON.stringify(result.message!.content),new RegExp('response-'+id));
  assert.equal(result.message!.chat_time,undefined);
  const start=children.find(r=>(r.message!.tool_calls?.[0] as any)?.id===id)!;
  assert.equal(start.message!.chat_time,new Date(1767000000002).toISOString());
 }
 const projected=filterUploadTraces(local,'pi').map(r=>r.message!);
 assert.deepEqual(projected.filter(m=>m.role==='tool').map(m=>m.tool_call_id),['nested','failed','p']);
 assert.match(String(projected.find(m=>m.tool_call_id==='failed')!.content),/is_error/);
 assert.equal(records.length,7);
 assert.doesNotMatch(JSON.stringify(records),/unowned/);
 assert.equal(events.at(-1)?.raw,undefined);
});

test('Pi reports an aborted settlement as cancelled even with no durable final answer',async()=>{
 const callbacks=new Map<string,Function>(),events:AgentEvent[]=[],entries:any[]=[];
 await piExtension({on(name,callback){callbacks.set(name,callback);}},async e=>{events.push(e);return {sessionId:'s',conversationId:e.turnKey??null,overview:'',context:''};});
 const ctx={cwd:'/fixture',sessionManager:{getSessionId:()=> 'session',getEntries:()=>entries,getBranch:()=>entries}};
 entries.push({id:'u',type:'message',message:{role:'user',content:'q'}});
 await callbacks.get('agent_settled')!({aborted:true},ctx);
 assert.equal(events.at(-1)?.event,'turn-end');
 assert.deepEqual(events.at(-1)?.raw,{status:'aborted'});
});
