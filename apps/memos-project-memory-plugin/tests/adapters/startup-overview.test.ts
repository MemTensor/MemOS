import test from 'node:test';
import assert from 'node:assert/strict';
import { Bridge } from '../../src/adapters/opencode-v1/extension/bridge.ts';
import { apply } from '../../src/adapters/deepseek-harness/extension/index.ts';
import { processHook } from '../../src/adapters/_shared/hooks.ts';
import type { AgentEvent, EventResult } from '../../src/adapters/types.ts';
import { createPlugin as clinePlugin } from '../../src/adapters/cline-cli/extension/index.ts';
import { createPlugin as openCodeV2 } from '../../src/adapters/opencode-v2/extension/index.ts';

function transport() {
 const events: AgentEvent[] = [], deliveries: unknown[] = [];
 const send = Object.assign(async (event: AgentEvent): Promise<EventResult> => {
  events.push(event);
  return { sessionId: event.event==='session-start'?'':'local', conversationId: event.turnKey??null,
   overview:'FRESH_OVERVIEW', context:'',
   ...(event.event==='turn-start'?{retrieval:{status:'FOUND' as const,content:'CURRENT_RECALL'}}:{}) };
 }, { activation:async()=>true, delivered:async(...args:unknown[])=>{deliveries.push(args);} });
 return {send,events,deliveries};
}

test('Bridge retains startup overview through the first real turn and acknowledges host delivery once',async()=>{
 const t=transport(),bridge=new Bridge('pi','/fixture',t.send);
 await bridge.start('native');
 await bridge.turn('native','u',[],'question');
 assert.match(bridge.historyContext('native'),/FRESH_OVERVIEW/);
 assert.match(bridge.historyContext('native'),/CURRENT_RECALL/);
 await bridge.delivered('native');await bridge.delivered('native');
 assert.doesNotMatch(bridge.historyContext('native'),/FRESH_OVERVIEW/);
 assert.equal(t.deliveries.length,1);
 assert.deepEqual(t.deliveries[0],['local',{agentType:'pi',nativeSessionId:'native'}]);
});

test('DSH awaits agent creation and acknowledges overview only after matching history commit',async()=>{
 const t=transport(),handlers=new Map<string,(...args:any[])=>any>();let provider:any;
 apply({tools:{register(){return()=>{};}},on(name,fn){handlers.set(name,fn);return()=>{};},effect(){},systemPrompt:{context(value){provider=value;return()=>{};}}},{},t.send);
 assert.ok(handlers.has('agent/created'));
 const injected:any[]=[],session={id:'native',header:{cwd:'/fixture'}},agent={session,inject(value:any){injected.push(value);}};
 await handlers.get('agent/created')!({agent,source:'startup'});
 assert.equal(t.events[0]!.event,'session-start');
 assert.equal(injected.length,1);assert.match(injected[0].content[0].text,/FRESH_OVERVIEW/);
 assert.equal(t.deliveries.length,0);
 handlers.get('session/event')!(session,{type:'user/message',seq:1,data:injected[0]});
 await handlers.get('session/flush')!(session);
 assert.equal(t.deliveries.length,1);
 const input={id:'u',role:'user',source:{kind:'user'},content:'question',timestamp:'2026-12-10T04:00:00.000Z'};
 await handlers.get('agent/pre-step')!({agent,messages:[input]},async()=>({kind:'enter',messages:[]}));
 assert.match(provider.text({agent}),/CURRENT_RECALL/);
 assert.doesNotMatch(provider.text({agent}),/FRESH_OVERVIEW/);
 assert.equal(injected.length,1);
});

test('DSH retries a failed overview acknowledgement without reinjecting',async()=>{
 const t=transport(),handlers=new Map<string,(...args:any[])=>any>();let attempts=0;
 t.send.delivered=async()=>{if(++attempts===1)throw new Error('temporary acknowledgement failure');};
 apply({tools:{register(){return()=>{};}},on(name,fn){handlers.set(name,fn);return()=>{};},effect(){},systemPrompt:{context(){return()=>{};}}},{},t.send);
 const injected:any[]=[],session={id:'native',header:{cwd:'/fixture'}},agent={session,inject(value:any){injected.push(value);}};
 await handlers.get('agent/created')!({agent,source:'resume'});
 handlers.get('session/event')!(session,{type:'user/message',seq:1,data:injected[0]});
 await handlers.get('session/flush')!(session);
 assert.equal(attempts,2);assert.equal(injected.length,1);
});

test('DSH keeps an already queued startup overview when the user later unbinds',async()=>{
 const t=transport(),handlers=new Map<string,(...args:any[])=>any>(),injected:any[]=[];
 let active=true;
 t.send.activation=async()=>active;
 apply({tools:{register(){return()=>{};}},on(event,handler){handlers.set(event,handler);return()=>{};},effect(){},systemPrompt:{context(){return()=>{};}}},{},t.send);
 const session={id:'native',header:{cwd:'/fixture'}},agent={session,inject(message:any){injected.push(message);}};
 await handlers.get('agent/created')!({agent,source:'startup'});
 active=false;
 const user={id:'user-1',role:'user',source:{kind:'user'},content:[{type:'text',text:'question'}]};
 const messages=[injected[0],user],decision={kind:'enter',messages};
 const result=await handlers.get('agent/pre-step')!({agent,messages},async()=>decision);
 assert.equal(result,decision);
 assert.match(result.messages[0].content[0].text,/FRESH_OVERVIEW/);
 assert.equal(result.messages[1],user);
 assert.equal(injected.length,1);
});

test('SessionStart hook emits overview before acknowledging host delivery',async()=>{
 const t=transport(),order:string[]=[];
 const request=Object.assign(t.send,{delivered:async()=>{order.push('ack');}});
 const output:any=await processHook('qwen-code',{session_id:'native',cwd:'/fixture',hook_event_name:'SessionStart'},
  {request,emit(value){order.push('emit');assert.match(JSON.stringify(value),/FRESH_OVERVIEW/);}});
 assert.match(output.hookSpecificOutput.additionalContext,/FRESH_OVERVIEW/);
 assert.deepEqual(order,['emit','ack']);
});

test('Cline setup fetches once and a host snapshot confirms initial overview delivery',async()=>{
 const t=transport(),plugin=clinePlugin(t.send);
 plugin.setup({},{session:{sessionId:'native'},cwd:'/fixture'});
 const user={id:'u',role:'user',content:[{type:'text',text:'question'}]},snapshot={agentId:'a',runId:'r',messages:[user]};
 const first=await plugin.hooks.beforeRun({snapshot});
 assert.match(first.appendContext!,/FRESH_OVERVIEW/);
 assert.equal(t.events.filter(event=>event.event==='session-start').length,1);
 assert.equal(t.deliveries.length,0);
 const injected={id:'injected',role:'user',metadata:{displayRole:'system',userRunSpan:0},content:[{type:'text',text:first.appendContext}]};
 await plugin.hooks.beforeModel({snapshot:{...snapshot,messages:[user,injected]}});
 assert.equal(t.deliveries.length,1);
 const second=await plugin.hooks.beforeRun({snapshot:{...snapshot,runId:'r2',messages:[{...user,id:'u2'}]}});
 assert.doesNotMatch(second.appendContext!,/FRESH_OVERVIEW/);
 assert.match(second.appendContext!,/CURRENT_RECALL/);
});

test('Cline restores a fresh startup overview beside an older hook context without repeating recall',async()=>{
 const t=transport(),plugin=clinePlugin(t.send);
 plugin.setup({},{session:{sessionId:'native'},cwd:'/fixture'});
 const user={id:'u',role:'user',content:[{type:'text',text:'question'}]};
 const old={id:'old-hook',role:'user',metadata:{displayRole:'system',userRunSpan:0},content:[{type:'text',text:'<memos-project-memory-context>\nOLD_OVERVIEW\nCURRENT_RECALL\n</memos-project-memory-context>'}]};
 const snapshot={agentId:'a',runId:'restored',messages:[user,old]};
 const result=await plugin.hooks.beforeRun({snapshot});
 assert.match(result.appendContext!,/FRESH_OVERVIEW/);
 assert.doesNotMatch(result.appendContext!,/CURRENT_RECALL/);
 assert.equal(t.deliveries.length,0);
 await plugin.hooks.beforeModel({snapshot});
 assert.equal(t.deliveries.length,0,'an older hook message cannot acknowledge the newly fetched overview');
 const fresh={...old,id:'new-hook',content:[{type:'text',text:result.appendContext!}]};
 const delivered={...snapshot,messages:[user,old,fresh]};
 await plugin.hooks.beforeModel({snapshot:delivered});
 assert.equal(t.deliveries.length,1);
 assert.equal((await plugin.hooks.beforeRun({snapshot:{...delivered,runId:'continued'}})).appendContext,undefined);
 assert.equal(t.deliveries.length,1);
});

test('OpenCode v2 handles its durable session.created event without using prompt as startup',async()=>{
 const t=transport(),callbacks=new Map<string,(value:any)=>any>();
 let release!:()=>void;
 const wait=new Promise<void>(resolve=>{release=resolve;});
 const cleanup=await openCodeV2(t.send).setup({location:{directory:'/fixture'},
  session:{async hook(name,fn){callbacks.set(name,fn);return{async dispose(){}};}},
  event:{async *subscribe(){yield{type:'session.created',data:{sessionID:'native'}};await wait;}}});
 try {
  await new Promise(resolve=>setTimeout(resolve,1));
  await callbacks.get('prompt')!({sessionID:'native',messageID:'u',prompt:[{type:'text',text:'question'}]});
  const context={sessionID:'native',system:[] as any[]};
  await callbacks.get('context')!(context);
  assert.match(context.system[0].text,/FRESH_OVERVIEW/);
  assert.equal(t.events.filter(event=>event.event==='session-start').length,1);
  assert.equal(t.deliveries.length,1);
 }finally{release();await cleanup();}
});
