import { isDeepStrictEqual } from 'node:util';
import { messageMetadata, sourceRow } from '../../_shared/transcript.ts';
import { executionMessage } from '../messages.ts';
import { guidanceStart, memoryGuidance } from '../../_shared/memory-guidance.ts';
import { randomUUID } from 'node:crypto';
import { userInputText } from '../../_shared/user-input.ts';
import { createNativeMcp, nativeMcpTools, type NativeMcp } from '../../_shared/native-mcp.ts';
import { nativeContextEnvironment } from '../../_shared/native-memos-tool.ts';
import { Bridge, message, type Data, type Send } from '../../opencode-v1/extension/bridge.ts';
interface Context {cwd:string;sessionManager:{getSessionId():string;getEntries():Data[];getBranch?():Data[]}}
interface Tool {name:string;execute(id:string,params:Data,signal:AbortSignal|undefined,onUpdate:unknown,ctx:Context):Promise<unknown>;[key:string]:unknown}
type BashFactory=(cwd:string,options?:{spawnHook?:(spawn:{command:string;cwd:string;env:NodeJS.ProcessEnv})=>{command:string;cwd:string;env:NodeJS.ProcessEnv}})=>Tool;
interface API {on(name:string,callback:(event:Data,ctx:Context)=>Promise<unknown>):void;registerTool?(tool:Tool):void}
// Pi persists details alongside content. Keep metadata only when it adds information.
function duplicateDetails(content:unknown,details:unknown):boolean {
 if(!Array.isArray(content)||content.length!==1||content[0]?.type!=='text'||typeof content[0].text!=='string')return false;
 try{return isDeepStrictEqual(JSON.parse(content[0].text),details);}
 catch{return false;}
}
export default function extension(pi:API, send?:Send, bashFactory?:BashFactory,injectedMcp?:NativeMcp):void|Promise<void> {
 let mcp=injectedMcp??createNativeMcp('pi'),mcpClosed=false;
 const bridges=new Map<string,Bridge>(); const inputs=new Map<string,{key:string;text:string}>(); const seen=new Map<string,Set<string>>();
 const calls=new Map<string,Readonly<{sid:string;key:string;tool:string}>>();
 const callOwners=new Map<string,string>();
 const userTurns=new Map<string,Map<string,string>>(),contexts=new Map<string,{key:string}>();
 const callKey=(sid:string,id:string)=>JSON.stringify([sid,id]);
 const get=(ctx:Context)=>{const id=ctx.sessionManager.getSessionId();let b=bridges.get(id);if(!b){b=new Bridge('pi',ctx.cwd,send);bridges.set(id,b);}return b;};
 const replay=async(ctx:Context,key=get(ctx).turns.get(ctx.sessionManager.getSessionId()))=>{
  const b=get(ctx),sid=ctx.sessionManager.getSessionId(),ids=seen.get(sid)??new Set<string>();seen.set(sid,ids);
  // getEntries includes abandoned tree branches. Only the host's current
  // parent chain can establish a newly delivered user or a tool owner.
  for(const entry of ctx.sessionManager.getBranch?.()??[])if(entry.id&&!ids.has(entry.id)){
   if(entry.type==='message'&&entry.message?.role==='user'){
    const turns=userTurns.get(sid)??new Map<string,string>(),prepared=contexts.get(sid);userTurns.set(sid,turns);
    const known=turns.get(entry.id);
    if(known)key=known;
    else if(prepared&&![...turns.values()].includes(prepared.key))key=prepared.key;
    else {
     // steer/followUp delivers another real user inside the running agent.
     // Its durable ID, not text or the latest input slot, owns the turn.
     if(key)await b.dispatch(sid,'turn-end',undefined,key);
     const nextKey=String(entry.id);key=nextKey;contexts.delete(sid);
     // Lifecycle time is delivery time: an earlier queued followUp can be
     // delivered after a later steer. Preserve its original clock in trace.
     await b.turn(sid,nextKey,[],userInputText(entry.message.content??''));
     if(b.turns.get(sid)===nextKey)contexts.set(sid,{key:nextKey});
    }
    if(key)turns.set(entry.id,key);
   }
   if(key)await b.trace(sid,sourceRow(entry),`entry:${entry.id}`,message(entry.message??{}),key);
   ids.add(entry.id);
  }
 };
 pi.on('session_start',async(_event,ctx)=>{
  if(mcpClosed&&!injectedMcp){mcp=createNativeMcp('pi');mcpClosed=false;}
  // Existing transcript history is not evidence for a newly submitted turn.
  seen.set(ctx.sessionManager.getSessionId(),new Set(ctx.sessionManager.getEntries().map(entry=>entry.id).filter(Boolean)));
  await get(ctx).start(ctx.sessionManager.getSessionId());
 });
 pi.on('input',async(event,ctx)=>{if(event.source!=='extension'&&!event.streamingBehavior)inputs.set(ctx.sessionManager.getSessionId(),{key:randomUUID(),text:userInputText(typeof event.text==='string'?event.text:'')});return {action:'continue'};});
 pi.on('before_agent_start',async(_event,ctx)=>{
  const sid=ctx.sessionManager.getSessionId();const b=get(ctx);const input=inputs.get(sid);
  if(!input)return;
  inputs.delete(sid);
  await replay(ctx);
  // An idle prompt reserves its turn before its durable user entry exists.
  // Queued users are identified from the delivered branch in replay above.
  contexts.delete(sid);
  await b.turn(sid,input.key,[],input.text);
  if(b.turns.get(sid)===input.key)contexts.set(sid,{key:input.key});
  if(!b.contexts.has(sid))return;
  const recall=b.historyContext(sid);
  const hasGuidance=ctx.sessionManager.getEntries().some(entry=>entry.message?.customType==='memos-project-memory'&&typeof entry.message.content==='string'&&entry.message.content.includes(guidanceStart));
  const content=[hasGuidance?'':memoryGuidance,recall].filter(Boolean).join('\n\n');
  if(!content)return;if(recall)await b.delivered(sid);
  return {message:{customType:'memos-project-memory',content,display:false}};
 });
 pi.on('context',async(event,ctx)=>{
  const sid=ctx.sessionManager.getSessionId(),b=get(ctx);
  const messages=(event.messages??[]).filter((item:Data)=>item.customType!=='memos-project-memory');
  try{await replay(ctx);}catch{return {messages};}
  if(!b.contexts.has(sid))return {messages};
  // This also runs for queued users. Replace only our carrier so the current
  // recall reaches the next request without growing the persisted history.
  const content=[memoryGuidance,b.overview(sid),b.context(sid)].filter(Boolean).join('\n\n');
  await b.delivered(sid);
  const index=messages.findLastIndex((item:Data)=>item.role==='user');
  if(index<0)return;
  // Custom messages become user-role model messages. Place recall before its
  // genuine user, not after a tool result as another apparent user request.
  const carrier={role:'custom',customType:'memos-project-memory',content,display:false,timestamp:Date.now()};
  return {messages:[...messages.slice(0,index),carrier,...messages.slice(index)]};
 });
 pi.on('tool_call',async(event,ctx)=>{
  if(typeof event.toolCallId!=='string')return;
  const sid=ctx.sessionManager.getSessionId(),id=callKey(sid,event.toolCallId);
  const guarded=nativeMcpTools.some(tool=>tool.nativeName===event.toolName);
  calls.delete(id);
  if(typeof event.parentToolCallId==='string'){
   const parent=calls.get(callKey(sid,event.parentToolCallId));
   const previous=callOwners.get(id);
   if(parent&&(!guarded||previous===undefined||previous===parent.key)){if(guarded)callOwners.set(id,parent.key);calls.set(id,Object.freeze({...parent,tool:event.toolName}));}else if(parent)callOwners.set(id,'');
   return;
  }
  try{await replay(ctx);}catch{return;}
  const entries=ctx.sessionManager.getBranch?.()??[];
  // Provider call IDs can repeat in later requests; the current durable
  // assistant is the last matching owner, not an older turn's first match.
  const index=entries.findLastIndex(entry=>entry.type==='message'&&entry.message?.role==='assistant'
   &&Array.isArray(entry.message.content)&&entry.message.content.some((part:Data)=>part.type==='toolCall'&&part.id===event.toolCallId));
  if(index<0)return;
  const user=entries.slice(0,index).findLast(entry=>entry.type==='message'&&entry.message?.role==='user');
  const key=user&&userTurns.get(sid)?.get(user.id),prepared=contexts.get(sid);
  if(key&&prepared?.key===key){
   const previous=callOwners.get(id);
   if(guarded&&previous!==undefined&&previous!==key){callOwners.set(id,'');return;}
   if(guarded)callOwners.set(id,key);calls.set(id,Object.freeze({sid,key,tool:event.toolName}));
  }
 });
 // message_end precedes persistence; agent_settled captures the final durable row.
 for(const name of ['message_end','tool_execution_start','tool_execution_end']) {
  pi.on(name,async(event,ctx)=>{
   await replay(ctx);
   const sid=ctx.sessionManager.getSessionId(),{toolCallId,parentToolCallId,toolName}=event;
   if(name==='message_end'||typeof toolCallId!=='string'||!toolCallId)return;
   const end=name==='tool_execution_end';
   if(end)calls.delete(callKey(sid,toolCallId));
   // Nested executions have no standalone durable rows. Their live parent, never
   // the most recent input, establishes which turn owns their arguments and result.
   if(typeof parentToolCallId!=='string'||!parentToolCallId||typeof toolName!=='string')return;
   const parent=calls.get(callKey(sid,parentToolCallId)),b=get(ctx);
   if(!parent||b.turns.get(sid)!==parent.key)return;
   const ids=seen.get(sid)!,id='nested:'+JSON.stringify([parent.key,parentToolCallId,toolCallId]);
   const sourceId=id+(end?':end':':start');
   if(ids.has(sourceId)||end&&(!ids.has(id+':start')||event.result===undefined))return;
   const raw=sourceRow(event);
   const body=executionMessage({...raw,type:name});
   if(!body)return;
   const nested=messageMetadata({...body,parentToolCallId},raw);
   ids.add(sourceId);
   await b.trace(sid,{type:name,message:nested},sourceId,nested,parent.key);
  });
 }
 pi.on('agent_settled',async(event,ctx)=>{
  const b=get(ctx),sid=ctx.sessionManager.getSessionId();
  await replay(ctx);
  const key=b.turns.get(sid);
  await b.dispatch(sid,'turn-end',undefined,key,undefined,event.aborted===true?'aborted':undefined);
  contexts.delete(sid);
  for(const [id,call] of calls)if(call.sid===sid)calls.delete(id);
 });
 pi.on('session_shutdown',async(_event,ctx)=>{
  const sid=ctx.sessionManager.getSessionId();await get(ctx).dispatch(sid,'session-end');
  for(const [id,call] of calls)if(call.sid===sid)calls.delete(id);
  for(const id of callOwners.keys())if(JSON.parse(id)[0]===sid)callOwners.delete(id);
  bridges.delete(sid);inputs.delete(sid);seen.delete(sid);userTurns.delete(sid);contexts.delete(sid);
  if(!bridges.size){await mcp.close();mcpClosed=true;}
 });
 if(!pi.registerTool)return;
 for(const definition of nativeMcpTools)pi.registerTool({
  name:definition.nativeName,label:'MemOS '+definition.name,description:definition.description,parameters:definition.inputSchema,
  async execute(toolCallId,params,signal,_onUpdate,ctx){
   const snapshot=calls.get(callKey(ctx.sessionManager.getSessionId(),toolCallId));
   const context=snapshot?.tool===definition.nativeName?get(ctx).currentCreation(snapshot.sid,snapshot.key)?.mcpContext:undefined;
   if(!context)throw new Error('This execution lacks valid host context');
   const result=await mcp.call(definition.name,params,context,signal);
   const {content,structuredContent:details}=result;
   return {content,...(details!==undefined&&!duplicateDetails(content,details)?{details}:{}),...(result.isError?{isError:true}:{})};
  },
 });
 const register=(factory:BashFactory)=>{
  const original=factory(process.cwd());
  pi.registerTool!({...original,async execute(toolCallId,params,signal,onUpdate,ctx){
   const sid=ctx.sessionManager.getSessionId(),id=callKey(sid,toolCallId),snapshot=calls.get(id);
   const tool=factory(ctx.cwd,{spawnHook:spawn=>({...spawn,env:nativeContextEnvironment(spawn.env,snapshot?.tool==='bash'?get(ctx).currentCreation(sid,snapshot.key)?.createContext??'':'')})});
   try{return await tool.execute(toolCallId,params,signal,onUpdate,ctx);}
   finally{calls.delete(id);}
  }});
 };
 if(bashFactory){register(bashFactory);return;}
 // Pi's extension loader resolves this host-owned SDK, including bundled builds.
 // It is not a plugin dependency and is never installed by the adapter.
 const sdk='@earendil-works/pi-coding-agent';
 return import(sdk).then(module=>{if(typeof module.createBashToolDefinition!=='function')throw new Error('Pi host lacks native bash spawnHook support');register(module.createBashToolDefinition);});
}
