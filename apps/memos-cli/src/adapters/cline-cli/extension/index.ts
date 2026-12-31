import { messageMetadata, object, sourceRow } from '../../_shared/transcript.ts';
import { Bridge, message, type Data, type Send } from '../../opencode-v1/extension/bridge.ts';
import { userInputText } from '../../_shared/user-input.ts';
import { isInjected } from '../../_shared/task-trace.ts';
import type { TraceInput } from '../../types.ts';
import { nativeMemos, memosToolDescription, memosToolSchema } from '../../_shared/native-memos-tool.ts';

import { guidanceStart, memoryGuidance } from '../../_shared/memory-guidance.ts';

const contextStart = '<memos-project-memory-context>';
function hostContext(value: Data): boolean {
 const metadata=object(value.metadata);
 return isInjected(value)||metadata.kind==='compaction_summary'||metadata.displayRole==='system'||metadata.userRunSpan===0;
}
function userMessage(value: Data): boolean {
 return value.role==='user'&&!hostContext(value)
  &&!(Array.isArray(value.content)&&value.content.length&&value.content.every((part:Data)=>['tool_result','tool-result','function_call_output'].includes(part.type)));
}
function currentRecords(messages: Data[], key: string): TraceInput[] {
 const start=messages.findLastIndex(item=>userMessage(item)&&item.id===key);
 if(start<0)return [];
 return messages.slice(start).filter(item=>typeof item.id==='string'&&!hostContext(item)).flatMap(item=>{
  const normalized=message(item);
  return normalized?[{sourceId:`message:${item.id}`,raw:sourceRow(item),message:messageMetadata(normalized,sourceRow(item)),nativeTurnId:key}]:[];
 });
}
function alreadyInjected(messages: Data[], key: string): boolean {
 const start=messages.findLastIndex(item=>userMessage(item)&&item.id===key);
 return messages.slice(start+1).some(item=>{
  if(!hostContext(item))return false;
  const text=userInputText(item.content??'');
  return text.includes(contextStart);
 });
}
function overviewInjected(messages:Data[],overview:string):boolean {
 return !!overview&&messages.some(item=>hostContext(item)&&userInputText(item.content??'').includes(overview));
}

/** Cline creates a fresh run for continuation; only a native user message creates a memory turn. */
export function createPlugin(send?:Send) {
 const sessions=new Map<string,Bridge>();const bindings=new Map<string,string>();
 const runs=new Map<string,{runId:string;key:string;messages:Data[]}>();
 const calls=new Map<string,Readonly<{sid:string;runId:string;agentId:string;key:string;context:string}>>();
 const callKey=(sid:string,run:string,id:string)=>JSON.stringify([sid,run,id]);
 const resolve=(snapshot:Data)=>{
  let sid=bindings.get(snapshot.agentId);
  if(!sid&&sessions.size===1){sid=sessions.keys().next().value!;bindings.set(snapshot.agentId,sid);}
  const bridge=sid?sessions.get(sid):undefined;
  if(!bridge||!sid)throw new Error('Cline runtime session cannot be resolved unambiguously');
  return {sid,bridge};
 };
 const runKey=(snapshot:Data,sid:string)=>{
  const run=runs.get(sid);
  return run&&run.runId===snapshot.runId?run.key:undefined;
 };
 const remember=(sid:string,snapshot:Data,extra?:Data,messages:Data[]=snapshot.messages??[])=>{
  const run=runs.get(sid);if(!run||run.runId!==snapshot.runId)return;
  const saved=new Map<string,Data>();
  for(const item of [...run.messages,...messages,...(extra?[extra]:[])])if(typeof item.id==='string')saved.set(item.id,item);
  run.messages=[...saved.values()];
 };
 return {name:'memos-project-memory',manifest:{capabilities:['hooks','tools']},
  setup(api:Data,ctx:Data){
   const sid=ctx.session?.sessionId,cwd=ctx.workspaceInfo?.rootPath??ctx.cwd;
   if(!sid||!cwd)throw new Error('Cline sessionId and workspace cwd required');
   const bridge=new Bridge('cline-cli',cwd,send);
   sessions.set(sid,bridge);
   let disposal:Promise<void>|undefined;
   ctx.onDispose?.(()=>disposal??=(async()=>{
    const run=runs.get(sid),key=run?.key??bridge.turns.get(sid);
    // Stop accepting calls before flushing the final real host snapshot. A
    // session close is a genuine boundary; a completed run can still continue.
    sessions.delete(sid);runs.delete(sid);
    for(const [agent,bound] of bindings)if(bound===sid)bindings.delete(agent);
    for(const [id,call] of calls)if(call.sid===sid)calls.delete(id);
    try {
     if(run)for(const record of currentRecords(run.messages,run.key))
      await bridge.trace(sid,record.raw,record.sourceId,record.message,run.key);
    } finally {await bridge.dispatch(sid,'session-end',undefined,key);}
   })());
   api.registerTool?.({name:'memos',description:memosToolDescription,inputSchema:memosToolSchema,
    async execute(input:Data,execution:Data){
     const missing=()=>({ok:false,status:'CONTEXT_MISSING',data:null,error:{message:'This tool call lacks valid execution context'}});
     if(execution.sessionId!==sid||typeof execution.runId!=='string'||typeof execution.toolCallId!=='string')return missing();
     const id=callKey(sid,execution.runId,execution.toolCallId),snapshot=calls.get(id);
     if(!snapshot||bridge.currentCreation(sid,snapshot.key)?.createContext!==snapshot.context||execution.agentId!==snapshot.agentId||execution.snapshot?.agentId!==snapshot.agentId
      ||execution.snapshot?.runId!==snapshot.runId
      ||execution.snapshot?.messages?.findLast(userMessage)?.id!==snapshot.key)return missing();
     if(!input||Object.keys(input).some(key=>key!=='args'))return {ok:false,status:'INVALID_INPUT',data:null,error:{message:'Only business args are supported'}};
     try{return await nativeMemos(input.args,snapshot.context);}
     finally{calls.delete(id);}
    },
   });
   // The host calls setup once per session before activating its loop. Bridge
   // serializes the first run behind this startup request, even for sync hosts.
   void bridge.start(sid).catch(()=>ctx.logger?.log?.('MemOS session overview preparation failed; continuing with current-turn retrieval.'));
  },
  hooks:{
   async beforeRun({snapshot}:{snapshot:Data}){
    const {sid,bridge}=resolve(snapshot),messages:Data[]=snapshot.messages??[];
    runs.delete(sid);
    const currentUser=messages.findLast(userMessage);
    if(typeof currentUser?.id!=='string'||!currentUser.id.trim())return {};
    if(typeof snapshot.runId!=='string'||!snapshot.runId.trim())return {};
    const key=currentUser.id,previous=bridge.turns.get(sid);
    // A finished runtime run can continue under the same native user message.
    // Only a new genuine user message establishes the next user-turn boundary.
    if(previous&&previous!==key)await bridge.dispatch(sid,'turn-end',undefined,previous);
    runs.set(sid,{runId:snapshot.runId,key,messages:[...messages]});
    const records=currentRecords(messages,key);
    if(bridge.turns.get(sid)!==key||!bridge.contexts.has(sid)) {
     await bridge.turn(sid,key,records,userInputText(currentUser.content??''));
    } else {
     // A continuation refreshes the existing turn without treating a run id or
     // a prior <hook_context> message as a fresh submitted question.
     const result=await bridge.dispatch(sid,'trace-available',records,key);
     if(result.retrievalMissing)await bridge.turn(sid,key,records,userInputText(currentUser.content??''));
    }
    const pendingOverview=bridge.pendingOverview(sid),injected=alreadyInjected(messages,key);
    if(!bridge.contexts.has(sid))return {};
    const guidance=messages.some(item=>hostContext(item)&&userInputText(item.content??'').includes(guidanceStart))?'':memoryGuidance;
    if(injected&&(!pendingOverview||overviewInjected(messages,pendingOverview))){await bridge.delivered(sid);return guidance?{appendContext:guidance}:{};}
    // The host snapshot is the delivery record. A compacted-away message must
    // be restored even if this process previously returned the same result.
    const appendContext=[pendingOverview,injected?'':bridge.context(sid)].filter(Boolean).join('\n\n');
    const content=[guidance,appendContext?`${contextStart}\n${appendContext}\n</memos-project-memory-context>`:''].filter(Boolean).join('\n\n');
    return content?{appendContext:content}:{};
   },
   async beforeModel({snapshot}:{snapshot:Data}){
    const {sid,bridge}=resolve(snapshot),key=runKey(snapshot,sid);
    const messages:Data[]=snapshot.messages??[],pendingOverview=bridge.pendingOverview(sid);
    remember(sid,snapshot);
    if(key&&alreadyInjected(messages,key)&&(!pendingOverview||overviewInjected(messages,pendingOverview)))await bridge.delivered(sid);
    if(key)await bridge.dispatch(sid,'trace-available',undefined,key);
   },
   async beforeTool(event:Data){
    if(event.toolCall?.toolName!=='memos')return;
    const {sid,bridge}=resolve(event.snapshot),key=runKey(event.snapshot,sid),runId=event.snapshot.runId,id=event.toolCall.toolCallId;
    if(typeof runId!=='string'||typeof id!=='string')return;
    const call=callKey(sid,runId,id);calls.delete(call);
    const context=bridge.currentCreation(sid,key)?.createContext;
    const agentId=event.snapshot.agentId,currentUser=event.snapshot.messages?.findLast(userMessage);
    if(key&&context&&typeof agentId==='string'&&currentUser?.id===key)calls.set(call,Object.freeze({sid,runId,agentId,key,context}));
   },
   async afterModel(event:Data){
    const {sid,bridge}=resolve(event.snapshot),key=runKey(event.snapshot,sid),assistant=event.assistantMessage;
    if(key&&assistant&&!hostContext(assistant))remember(sid,event.snapshot,assistant);
    if(key&&assistant&&!hostContext(assistant))await bridge.trace(sid,sourceRow(assistant),assistant.id?`message:${assistant.id}`:undefined,message(assistant),key);
   },
   async afterTool(event:Data){
    const {sid,bridge}=resolve(event.snapshot),key=runKey(event.snapshot,sid);
    // Cline creates the native tool message after afterTool. Its tool-finished
    // event supplies the real message id and timestamp to onEvent below.
    if(key)await bridge.dispatch(sid,'trace-available',undefined,key);
   },
   async onEvent(event:Data){
    if(!event.snapshot||!event.message?.id||hostContext(event.message))return;
    const {sid,bridge}=resolve(event.snapshot),key=runKey(event.snapshot,sid);
    if(key)remember(sid,event.snapshot,event.message);
    if(key)await bridge.trace(sid,sourceRow(event.message),`message:${event.message.id}`,message(event.message),key);
   },
   async afterRun(event:Data){
    const {sid,bridge}=resolve(event.snapshot),key=runKey(event.snapshot,sid);
    remember(sid,event.snapshot,undefined,event.result?.messages??event.snapshot.messages??[]);
    try {
     if(key&&await bridge.active(sid))for(const record of currentRecords(event.result?.messages??[],key))
      await bridge.trace(sid,record.raw,record.sourceId,record.message,key);
    } finally {
     for(const [id,call] of calls)if(call.sid===sid&&call.runId===event.snapshot.runId)calls.delete(id);
    }
    // afterRun settles this SDK run, not the native user's continuable turn.
   },
  },
 };
}
export default createPlugin();
