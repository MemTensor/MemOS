import test from 'node:test';
import assert from 'node:assert/strict';
import piExtension from '../../src/adapters/pi/extension/index.ts';
import type { AgentEvent, EventResult } from '../../src/adapters/types.ts';
import type { Send } from '../../src/adapters/opencode-v1/extension/bridge.ts';

test('Pi consumes steer/followUp users as distinct turns and keeps old tool snapshots immutable',async()=>{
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
 const old=events.find(event=>event.event==='turn-start')!.turnKey;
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
 assert.equal(spawns[0].env.MEMOS_PM_BIND_CONTEXT,`token:${old}`);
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
