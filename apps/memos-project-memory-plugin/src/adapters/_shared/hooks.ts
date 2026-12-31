import { claudeBatchEvent } from '../claude-code/profile.ts';
import { cursorMcpEvent } from '../cursor-cli/profile.ts';
import { qwenDisplayKey } from '../qwen-code/hooks.ts';
import { grokHookOwner, grokSessionMismatch } from '../grok-build/transcript.ts';
import { antigravityIdentity, antigravityOutput } from '../antigravity-cli/hooks.ts';
import { devinWorkspace } from '../devin-cli/hooks.ts';
import { buddyStartupDirectory, codeBuddyStartupRecall } from '../codebuddy-cli/hooks.ts';
import { awaitingNative } from './hook-messages.ts';
import { decodeHookTranscript, transcriptNotification } from './hook-transcript.ts';
import { stageCapture } from './capture-inbox.ts';
import { randomUUID, createHash } from 'node:crypto';
import { resolve } from 'node:path';
import { kimiHook, kimiOutput, kimiPrompt, kimiTurnId } from '../kimi-code/capture.ts';
import type { AgentEvent, EventResult, Message, TraceInput } from '../types.ts';
import { object, textField, captureEvent, isoTime, hookErrorMessage } from './transcript.ts';
import { normalizeTaskTrace, isInjected, isInternalTranscriptRecord } from './task-trace.ts';
import { userInputText } from './user-input.ts';
import { withHookAgent } from './client.ts';
import { contextWorkMs, withDeadline, throwIfExpired } from './deadline.ts';
import { claudeProjectFile, exportClaudeSession } from '../claude-code/hooks.ts';
import { prepareQwenWorkHook, qwenWorkHook, qwenWorkSubmission } from '../qwenwork-cn/hooks.ts';
import { workBuddyUserText } from '../workbuddy/normalize.ts';
import { workBuddyBoundary, workBuddyHook } from '../workbuddy/turn.ts';
import { cursorBoundary, cursorProjectFile, cursorSession, cursorHookError, cursorOutput, cursorResultId, cursorSourceEvent } from '../cursor-cli/hooks.ts';
import { copilotBoundary, copilotOutput, copilotHook } from '../copilot-cli/capture.ts';
import { retrievalNotice, withMemoryGuidance } from './memory-guidance.ts';
import { createIdentity, requestCreateContext, type CreateContextRequest } from './create-context.ts';
import { userIdentity } from './user-identity.ts';

export { hookErrorMessage } from './transcript.ts';
export { hookEvents } from '../registry.ts';
const eventName = (raw: Record<string,unknown>, fallback?: string): string => textField(raw,'hook_event_name','hookEventName') ?? fallback ?? '';
const normalizedName = (name:string):string => name.replace(/_/g,'').toLowerCase();
const isStart = (name:string):boolean => normalizedName(name)==='sessionstart';

// Grok also executes compatible Claude hooks, including before a transcript exists.
function foreignHook(agent:string,input:unknown,env:NodeJS.ProcessEnv) {
 if(!['claude-code','cursor-cli','grok-build'].includes(agent))return false;
 const raw=object(input),session=textField(raw,'sessionId','session_id','conversation_id');
 if(raw.sessionId && raw.session_id && raw.sessionId!==raw.session_id)return true;
 if(agent==='grok-build'?grokSessionMismatch(session,env):grokHookOwner(raw,env,session))return true;
 for(const path of [raw.transcriptPath,raw.transcript_path]){
  if(typeof path!=='string')continue;
  const file=resolve(path);
  if(agent!=='cursor-cli'&&cursorProjectFile(file))return true;
  if(agent!=='claude-code'&&claudeProjectFile(file))return true;
 }
 return false;
}

function hookIdentity(agentType:string,input:unknown,env:NodeJS.ProcessEnv,name:string) {
 const raw=object(input);
 const camel=['copilot-cli','grok-build','antigravity-cli','antigravity-app'].includes(agentType);
 const nativeSessionId=agentType==='cursor-cli' ? cursorSession(raw) : camel ? textField(raw,'sessionId','conversationId','session_id') : textField(raw,'session_id','sessionId');
 if (!nativeSessionId) throw new Error(`${agentType}: hook has no native session ID`);
 const roots=raw.workspace_roots ?? raw.workspacePaths;
 // WorkBuddy and CodeBuddy CLI can omit cwd from SessionStart and pass it via the environment.
 const startupDir=(agentType==='workbuddy'||agentType==='codebuddy-cli') && isStart(name) && roots==null
   ? buddyStartupDirectory(env) : undefined;
 const cwd=textField(raw,'cwd','workspaceRoot') ?? (agentType==='devin-cli' ? devinWorkspace(env) : undefined)
   ?? (Array.isArray(roots)&&roots.length===1&&typeof roots[0]==='string'?roots[0]:undefined)
   ?? startupDir;
 if (!cwd) throw new Error(`${agentType}: unambiguous workspace path required`);
 return {nativeSessionId,cwd};
}

export async function normalizeHook(agentType:string,input:unknown,options:{event?:string;env?:NodeJS.ProcessEnv}={}):Promise<AgentEvent> {
 return normalizeCapturedHook(agentType,captureEvent(object(input)),options);
}

function hookKind(agent:string,name:string): AgentEvent['event'] {
 const kind=normalizedName(name);
 switch(kind){
  case 'sessionstart':return 'session-start';
  case 'sessionend':return 'session-end';
  case 'userpromptsubmit':case 'userpromptsubmitted':return 'turn-start';
  case 'stop':return 'turn-end';
 }
 if(agent==='cursor-cli')return cursorBoundary(kind)??'trace-available';
 if(agent==='copilot-cli')return copilotBoundary(kind)??'trace-available';
 return 'trace-available';
}

function hookBoundary(agentType:string,raw:Record<string,unknown>,name:string) {
 const event=hookKind(agentType,name);
 if (agentType==='workbuddy') return workBuddyBoundary(raw,event);
 const nativeTurnId=(agentType==='kimi-code'?kimiTurnId(raw):undefined)??textField(raw,'prompt_id','promptId','generation_id','turn_id','turnId');
 if (agentType==='antigravity-app' && name==='PreInvocation' && nativeTurnId && textField(raw,'prompt'))
   return {event:'turn-start' as const,nativeTurnId};
 return {event,nativeTurnId};
}

async function normalizeCapturedHook(agentType:string,raw:Record<string,any>,options:{event?:string;env?:NodeJS.ProcessEnv}, mode: 'capture' | 'interactive' = 'capture', submission?:TraceInput):Promise<AgentEvent> {
 const env=options.env ?? process.env; const name=eventName(raw,options.event);
 const {nativeSessionId,cwd}=hookIdentity(agentType,raw,env,name);
 const compact=['precompact','postcompact','postcompaction'].includes(normalizedName(name)) || isStart(name) && raw.source==='compact';
 // A compaction callback can wake the reader, but neither its text nor its ID owns a task.
 if(compact)raw={hook_event_name:name,createdAt:raw.createdAt,timestamp:raw.timestamp,source:raw.source,
   transcript_path:raw.transcript_path??raw.transcriptPath,agent_transcript_path:raw.agent_transcript_path};
 const {event:kind,nativeTurnId}=hookBoundary(agentType,raw,name);
 const event:AgentEvent={agentType,nativeSessionId,cwd,event:kind,raw};
 if (nativeTurnId) event.nativeTurnId=nativeTurnId;
 if (agentType==='copilot-cli') return copilotHook(event,name,env);
 if (agentType==='codex-cli') return transcriptNotification(event,name,env);
 if (event.event==='turn-start'&&!nativeTurnId) {
   const identity=textField(raw,'message_id','messageId','event_id') ?? (raw.timestamp!==undefined?String(raw.timestamp):undefined);
   event.turnKey=identity ? `${name}:${identity}` : `${name}:${randomUUID()}`;
 }
 if (agentType==='kimi-code') return kimiHook(event,name,env);
 if (agentType==='claude-code') return transcriptNotification(event,name,env);
 // A prompt-bearing submit does not wait for transcript replay. Subsequent callbacks recover the full turn.
 const {records,handled}=await decodeHookTranscript(event,name,env,mode==='interactive',submission);
 if(agentType==='qwenwork-cn')return qwenWorkHook(event);
 if(agentType==='workbuddy')return workBuddyHook(event,name);
 if(compact||handled)return event;
 const prompt=textField(raw,'submitted_prompt','prompt');
 const callId=textField(raw,'tool_use_id','toolUseId','tool_call_id');
 const output=raw.tool_response ?? raw.toolResult ?? raw.tool_output;
 const toolName=textField(raw,'tool_name','toolName'), toolInput=raw.tool_input !== undefined ? raw.tool_input : raw.toolInput;
 const toolEvent=normalizedName(name);
 let message:Message|undefined;
 if (kind==='turn-start'&&prompt!==undefined) message={role:'user',content:prompt};
 else if (toolEvent.startsWith('posttooluse')) {
   const failed=toolEvent==='posttoolusefailure', body=output ?? textField(raw,'error_message','errorMessage') ?? raw.error ?? '';
   message={role:'tool',content:typeof body==='string'?body:JSON.stringify(body),tool_call_id:callId,...(toolName?{name:toolName}:{}),...(toolInput!==undefined?{tool_input:toolInput}:{}),...(failed?{isError:true}:{})};
 }
 else {
   const content=textField(raw,'last_assistant_message','lastAssistantMessage','text','displayed_text');
   if(content!==undefined)message={role:'assistant',content};
 }
 // Use the host identity first. Only an undated, ID-less boundary needs
 // a turn-scoped fallback to make identical retries idempotent.
 let sourceKey=textField(raw,'event_id','message_id','messageId')??callId??(raw.timestamp!=null?String(raw.timestamp):undefined);
 if(!sourceKey&&nativeTurnId&&message&&(kind==='turn-start'||kind==='turn-end'))
   sourceKey=nativeTurnId+':'+createHash('sha256').update(JSON.stringify(message)).digest('hex');
 sourceKey??=event.turnKey??randomUUID();
 if(agentType==='qwen-code')sourceKey=qwenDisplayKey(name,raw,sourceKey);
 // The storage boundary keeps task messages only; lifecycle hooks still establish identity.
 const suffix=agentType==='cursor-cli'?cursorResultId(toolEvent,callId):undefined;
 const hookRecord:TraceInput={sourceId:`hook:${nativeSessionId}:${suffix??name+':'+sourceKey}`,raw:{...raw,hook_event_name:name},message,nativeTurnId};
 records.push(hookRecord);
 return event;
}

export function hookOutput(agentType:string,name:string,result:EventResult,input:unknown={}):unknown {
 if(agentType==='cursor-cli')return cursorOutput(name,result.context);
 if(!result.context||agentType==='grok-build')return '';
 if(agentType==='copilot-cli')return copilotOutput(name,result.context,input);
 if(agentType==='antigravity-cli'||agentType==='antigravity-app')return antigravityOutput(name,result.context);
 if(agentType==='kimi-code')return kimiOutput(hookKind(agentType,name),name,result.context);
 if(isStart(name)||hookKind(agentType,name)==='turn-start'||['PostCompact','PostCompaction'].includes(name))return {hookSpecificOutput:{hookEventName:name,additionalContext:result.context}};
 return '';
}

/** Retrieval input is independent of the observational transcript/capture path. */
function hookUserInput(event: AgentEvent, name: string): string {
 const raw = object(event.raw);
 if ([raw, object(raw.message), object(raw.payload)].some(isInjected)) return '';
 if (event.agentType === 'qwenwork-cn' || event.agentType === 'antigravity-cli') {
  if (event.event !== 'turn-start') return '';
  if (event.agentType==='qwenwork-cn') {
   const submitted=qwenWorkSubmission(raw);
   if (submitted!==undefined) return submitted;
  }
  const key = event.nativeTurnId ?? event.turnKey;
  if (!key) return '';
  const user = event.records?.findLast(record=>userIdentity(record.raw,event.agentType)?.nativeTurnId===key);
  const message = user && normalizeTaskTrace(event.agentType,user)?.message;
  return message?.role==='user' ? userInputText(message.content) : '';
 }
 if (event.agentType==='antigravity-app' && name==='PreInvocation') return event.event==='turn-start'?textField(raw,'prompt')??'':'';
 if (hookKind(event.agentType,name)!=='turn-start') return '';
 const value = ['copilot-cli','cursor-cli'].includes(event.agentType) ? raw.prompt
  : typeof raw.submitted_prompt === 'string' ? raw.submitted_prompt : raw.prompt;
 if (event.agentType==='kimi-code') return kimiPrompt(value);
 if (typeof value !== 'string') return '';
 return userInputText(event.agentType==='workbuddy' ? workBuddyUserText(value) : value);
}

interface HookOptions {event?:string;env?:NodeJS.ProcessEnv;deadlineAt?:number;request?:((event:AgentEvent)=>Promise<EventResult>) & {activation?:typeof import('./client.ts').isMemoryActive;createContext?:CreateContextRequest;delivered?:(sessionId:string,identity:Pick<AgentEvent,'agentType'|'nativeSessionId'>)=>Promise<void>};emit?:(output:unknown)=>void}
export async function processHook(agentType:string,input:unknown,options:HookOptions={}):Promise<unknown> {
 if(foreignHook(agentType,input,options.env??process.env))return '';
 const deadlineAt=options.deadlineAt??Date.now()+contextWorkMs;
 const work = () => withDeadline(deadlineAt,()=>processHookWork(agentType,input,{...options,deadlineAt}));
 return options.request ? work() : withHookAgent(agentType, work);
}

async function processHookWork(agentType:string,input:unknown,options:HookOptions):Promise<unknown> {
 const name=eventName(object(input),options.event), env=options.env??process.env;
 if(hookKind(agentType,name)==='turn-start'&&isInternalTranscriptRecord(agentType,object(input)))return '';
 const identity=hookIdentity(agentType,input,env,name);
 const createRequest=options.request?options.request.createContext:requestCreateContext;
 let submission:TraceInput|undefined;
 if(agentType==='qwenwork-cn'){
   const prepared=await prepareQwenWorkHook(object(input),{agentType,...identity,event:hookKind(agentType,name)},env,createRequest);
   if(!prepared)return '';
   input=prepared.raw;
   submission=prepared.submission;
 }
 const receipt=captureEvent(object(input));
 const preparedCopilot=agentType==='copilot-cli'?await normalizeCapturedHook(agentType,receipt,options,'interactive'):undefined;
 if(agentType==='claude-code'&&isStart(name))await exportClaudeSession(identity.nativeSessionId,env).catch(()=>{});
 const rawInput=object(input),{event:kind,nativeTurnId}=hookBoundary(agentType,rawInput,name);
 const submissionKey=kind==='turn-start'&&!nativeTurnId?`${name}:${textField(rawInput,'message_id','messageId','event_id')??String(receipt.timestamp??receipt.createdAt)}`:undefined;
 let metadata=createIdentity({agentType,...identity,event:kind,
  nativeTurnId:preparedCopilot?.nativeTurnId??nativeTurnId,turnKey:preparedCopilot?.turnKey??submissionKey,createdAt:isoTime(rawInput.chat_time ?? rawInput.timestamp ?? object(rawInput.message).chat_time) ?? receipt.createdAt});

 const event=preparedCopilot??await normalizeCapturedHook(agentType,receipt,options,'interactive',submission);
 throwIfExpired(options.deadlineAt);
 event.deadlineAt=options.deadlineAt;
 if(submissionKey&&!event.nativeTurnId&&!preparedCopilot)event.turnKey=submissionKey;
 if(agentType==='kimi-code'||event.event!==metadata.event||event.parentNativeSessionId)metadata=createIdentity({...event,createdAt:metadata.createdAt});
 const userInput=agentType==='grok-build'?'':hookUserInput(event,name);
 if(userInput)event.userInput=userInput;
 const child=agentType==='cursor-cli'?await cursorSourceEvent(event,name,env):undefined;
 const acknowledge=options.request?undefined:await stageCapture(event);
 const childAck=child&&!options.request?await stageCapture(child):undefined;
 if(createRequest) {
  try{
   if(agentType==='antigravity-cli')metadata=await antigravityIdentity(metadata,name,rawInput,env);
   const creation=await createRequest(metadata);
   const callId=textField(rawInput,'tool_use_id','toolUseId','tool_call_id');
   if(normalizedName(name)==='pretooluse'&&nativeTurnId&&callId&&creation.mcpContext&&!options.request){
     const {serviceRequest}=await import('./client.ts');
     await serviceRequest('/api/mcp-context',{agentType,nativeSessionId:identity.nativeSessionId,toolCallId:callId,context:creation.mcpContext});
   }
  }catch{/* Optional creation identity failure never changes observational capture. */}
 }
 throwIfExpired(options.deadlineAt);
 const activation=options.request ? options.request.activation : (await import('./client.ts')).isMemoryActive;
 throwIfExpired(options.deadlineAt);
 if(activation&&!await activation(agentType,identity.cwd,identity.nativeSessionId)) {
  throwIfExpired(options.deadlineAt);
  const output=hookOutput(agentType,name,{sessionId:'',conversationId:null,context:'',overview:''},input);
  if(output!==''&&options.emit)options.emit(output);
  return output;
 }
 const request=options.request ?? (async(event:AgentEvent)=>{
   const {serviceRequest}=await import('./client.ts');
   return serviceRequest<EventResult>('/api/events',event);
 });
 if(child&&(!activation||await activation(agentType,event.cwd,child.nativeSessionId,event.nativeSessionId))){
   const saved=await request(child);
   if(saved.captured)await childAck?.();
 }
 const result=await request(event);
 // A start still returns retrieval context while the native prompt is pending.
 // For Stop the service acknowledges only after resolving persisted ownership.
 if(result.captured&&(event.event!=='turn-start'||!awaitingNative(event)))await acknowledge?.();
 throwIfExpired(options.deadlineAt);
 const enabled=!!(result.sessionId||result.conversationId||result.overview);
 const notice=enabled&&event.event==='turn-start'&&userInput.trim()?retrievalNotice(result.retrieval?.status):'';
 const recall=agentType==='codebuddy-cli'?codeBuddyStartupRecall(rawInput,result.retrieval?.content):result.retrieval?.content;
 const context=isStart(name)?[result.overview,recall].filter(Boolean).join('\n\n'):notice||result.context;
 const output=hookOutput(agentType,name,{...result,context:enabled?withMemoryGuidance(context):context},input);
 if(output!==''&&options.emit){
  options.emit(output);
  if(isStart(name)&&result.overview&&!result.overviewDelivered) {
   try {
    const identity={agentType,nativeSessionId:event.nativeSessionId};
    if(options.request)await options.request.delivered?.(result.sessionId,identity);
    else {const {serviceRequest}=await import('./client.ts');await serviceRequest('/api/context-delivery',result.sessionId?{sessionId:result.sessionId}:identity);}
   }catch{/* The host already received context; an acknowledgement failure must not discard it. */}
  }
 }
 return output;
}

// A null decision completes the callback silently. Undefined continues ordinary capture.
type ToolHook = (name: string, input: unknown) => Promise<unknown>;
export async function runHook(agentType:string, toolHook?: ToolHook):Promise<void> {
 await withHookAgent(agentType, () => dispatchHook(agentType, toolHook));
}

async function dispatchHook(agentType: string, toolHook?: ToolHook): Promise<void> {
 try {
   const chunks:Buffer[]=[];for await(const chunk of process.stdin)chunks.push(Buffer.from(chunk));
   let input=JSON.parse(Buffer.concat(chunks).toString('utf8'));
   if(agentType==='antigravity-cli'||agentType==='antigravity-app'){
     const {antigravityProjects}=await import('../antigravity-app/projects.ts');
     const session=textField(object(input),'conversationId','conversation_id','cascadeId','sessionId','session_id');
     const desktop=session ? antigravityProjects().lookup(session) : undefined;
     if (agentType==='antigravity-app') {
       if (!desktop?.project) return;
       const {desktopInput}=await import('../antigravity-app/conversation.ts');
       input=desktopInput(input,eventName(object(input),process.argv[2]));
       if (!input) return;
     } else if (desktop || /[\\\/]\.gemini[\\\/]antigravity[\\\/]/.test(String(textField(object(input),'transcriptPath','transcript_path') ?? ''))) return;
   }
   if(foreignHook(agentType,input,process.env))return;
   const name=eventName(object(input),process.argv[2]);
   if(toolHook && (agentType==='claude-code'&&normalizedName(name)===normalizedName(claudeBatchEvent)
       ||agentType==='cursor-cli'&&name===cursorMcpEvent)){
     const decision=await toolHook(name,input);
     if(decision)process.stdout.write(JSON.stringify(decision));
     return;
   }
   if(toolHook && (normalizedName(name)==='pretooluse'||normalizedName(name).startsWith('posttooluse'))){
     const decision=await toolHook(name,input);
     if(decision===null)return;
     if(normalizedName(name)==='pretooluse'&&decision) {
       process.stdout.write(JSON.stringify(decision));
       return;
     }
   }
   await processHook(agentType,input,{event:process.argv[2],emit:(output)=>{process.stdout.write(typeof output==='string'?output:JSON.stringify(output));}});
 } catch(error) {
   process.stderr.write(`[memos-project-memory] ${hookErrorMessage(error)}\n`);
   if(agentType==='cursor-cli')cursorHookError(process.argv[2]??'');
   // Observational integration must never veto a user prompt or tool operation.
 }
}
