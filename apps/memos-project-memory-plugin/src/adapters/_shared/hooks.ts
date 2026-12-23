import { stageCapture } from './capture-inbox.ts';
import { randomUUID, createHash } from 'node:crypto';
import { homedir } from 'node:os';
import { join, resolve, sep, basename } from 'node:path';
import { readFile, readdir } from 'node:fs/promises';
import { statSync, type Stats } from 'node:fs';
import type { AgentEvent, EventResult, Message, TraceInput } from '../types.ts';
import { object, textField, readTranscript, captureEvent, isoTime } from './transcript.ts';
import { normalizeTaskTrace, isInjected, isInternalTranscriptRecord } from './task-trace.ts';
import { userInputText } from './user-input.ts';
import { withHookAgent } from './client.ts';
import { contextWorkMs, withDeadline, throwIfExpired } from './deadline.ts';
import { claudeNotification, claudeToolEvents, exportClaudeSession } from '../claude-code/hooks.ts';
import { engineTurn } from '../qwenwork-cn/engine.ts';
import { normalizeWorkBuddyRecord, workBuddyRequestIds } from '../workbuddy/normalize.ts';
import { compactUploadMessage } from './message-content.ts';
import { cursorSource, cursorTranscript } from '../cursor-cli/source.ts';
import { copilotEvent, copilotNotification } from '../copilot-cli/capture.ts';
import { retrievalNotice, withMemoryGuidance } from './memory-guidance.ts';
import { createIdentity, requestCreateContext, type CreateContextRequest } from './create-context.ts';
import { userIdentity, readUserIdentity } from './user-identity.ts';

const standardEvents = ['SessionStart','UserPromptSubmit','PostToolUse','Stop','SessionEnd','PreCompact'];
export const hookEvents: Record<string,string[]> = {
 'claude-code':[...standardEvents,...claudeToolEvents], 'codex-cli':[...standardEvents,'PreToolUse','PostCompact','Interrupt','SubagentStop'],
 'cursor-cli':['sessionStart','sessionEnd','beforeSubmitPrompt','preToolUse','beforeMCPExecution','postToolUse','postToolUseFailure','afterAgentResponse','stop','preCompact','subagentStart','subagentStop'],
 'copilot-cli':['sessionStart','userPromptTransformed','postToolUse','postToolUseFailure','agentStop','sessionEnd'],
 'grok-build':[...standardEvents,'PreToolUse','PostToolUseFailure','SubagentStop'], 'qwen-code':[...standardEvents,'PostToolUseFailure','MessageDisplay'],
 'kimi-code':[...standardEvents,'Interrupt'], 'factory-droid':[...standardEvents,'SubagentStop','Notification'],
 'zcode':['SessionStart','UserPromptSubmit','PostToolUse','PostToolUseFailure','Stop'],
 'trae':['SessionStart','UserPromptSubmit','PostToolUse','Stop','Notification'],
 'antigravity-cli':['SessionStart','PreInvocation','PostInvocation','PreToolUse','PostToolUse','Stop'],
 'devin-cli':[...standardEvents.filter(x=>x!=='PreCompact'),'PostCompaction'], 'deepagents-dcode':[...standardEvents,'SubagentStop'],
 'qwenwork-cn':['SessionStart','UserPromptSubmit','PreToolUse','PostToolUse','PostToolUseFailure','Stop','SessionEnd'],
 'workbuddy':[...standardEvents,'PreToolUse','PostToolUseFailure','SubagentStop'], 'codebuddy-cli':[...standardEvents,'PostCompact'],
};
const eventName = (raw: Record<string,unknown>, fallback?: string): string => textField(raw,'hook_event_name','hookEventName') ?? fallback ?? '';
const normalizedName = (name:string):string => name.replace(/_/g,'').toLowerCase();
const isEnd = (name:string):boolean => ['stop','agentstop'].includes(normalizedName(name));
const isStart = (name:string):boolean => normalizedName(name)==='sessionstart';
const isPrompt = (name:string):boolean => ['userpromptsubmit','userpromptsubmitted','userprompttransformed','beforesubmitprompt'].includes(normalizedName(name));

async function kimiTranscript(sessionId: string, env: NodeJS.ProcessEnv): Promise<string | undefined> {
 const base=env.KIMI_CODE_HOME ?? join(env.HOME ?? homedir(),'.kimi-code');
 // Official session index maps sessionId directly to sessionDir, without recency guesses.
 try {
  const index=await readFile(join(base,'session_index.jsonl'),'utf8');
  for(const line of index.trim().split('\n').reverse()){
   if(!line)continue;const record=object(JSON.parse(line));
   if(record.sessionId!==sessionId||typeof record.sessionDir!=='string')continue;
   const directory=resolve(record.sessionDir);const sessions=resolve(base,'sessions');
   if(directory.startsWith(sessions+sep)&&basename(directory)===sessionId)return join(directory,'agents','main','wire.jsonl');
  }
 } catch(error) { if(object(error).code!=='ENOENT')throw error; }
 // Older local index may not yet be flushed; exact ID directory lookup stays unambiguous.
 try { for (const key of await readdir(join(base,'sessions'))) {
   const path=join(base,'sessions',key,sessionId,'agents','main','wire.jsonl');
   try { await readFile(path); return path; } catch(error) { if (object(error).code!=='ENOENT') throw error; }
 } } catch(error) { if (object(error).code!=='ENOENT') throw error; }
 return undefined;
}

// Grok also executes compatible Claude hooks, including before a transcript exists.
function foreignHook(agent:string,input:unknown,env:NodeJS.ProcessEnv) {
 if(!['claude-code','cursor-cli','grok-build'].includes(agent))return false;
 const raw=object(input),session=textField(raw,'sessionId','session_id','conversation_id');
 if(raw.sessionId && raw.session_id && raw.sessionId!==raw.session_id)return true;
 if(agent==='grok-build'&&env.GROK_SESSION_ID&&env.GROK_SESSION_ID!==session)return true;
 if(agent!=='grok-build'&&((session&&env.GROK_SESSION_ID===session)||
    (raw.workspaceRoot&&raw.sessionId&&raw.hookEventName&&raw.hook_event_name)))return true;
 for(const path of [raw.transcriptPath,raw.transcript_path]){
  if(typeof path!=='string')continue;
  const file=resolve(path);
  if(agent!=='grok-build'&&(/\/\.grok\/(?:agent-host|sessions)\//.test(file)||
     (env.GROK_HOME&&file.startsWith(resolve(env.GROK_HOME)+sep))))return true;
  if(agent!=='cursor-cli'&&file.includes('/.cursor/projects/'))return true;
  if(agent!=='claude-code'&&file.includes('/.claude/projects/'))return true;
 }
 return false;
}

function hookIdentity(agentType:string,input:unknown,env:NodeJS.ProcessEnv) {
 const raw=object(input);
 const camel=['copilot-cli','grok-build','antigravity-cli'].includes(agentType);
 const nativeSessionId=agentType==='cursor-cli' ? textField(raw,'conversation_id','session_id') : camel ? textField(raw,'sessionId','conversationId','session_id') : textField(raw,'session_id','sessionId');
 if (!nativeSessionId) throw new Error(`${agentType}: hook has no native session ID`);
 const roots=raw.workspace_roots ?? raw.workspacePaths;
 const cwd=textField(raw,'cwd','workspaceRoot') ?? env.DEVIN_PROJECT_DIR ?? (Array.isArray(roots)&&roots.length===1&&typeof roots[0]==='string'?roots[0]:undefined);
 if (!cwd) throw new Error(`${agentType}: unambiguous workspace path required`);
 return {nativeSessionId,cwd};
}

export async function normalizeHook(agentType:string,input:unknown,options:{event?:string;env?:NodeJS.ProcessEnv}={}):Promise<AgentEvent> {
 return normalizeCapturedHook(agentType,captureEvent(object(input)),options);
}

async function normalizeCapturedHook(agentType:string,raw:Record<string,any>,options:{event?:string;env?:NodeJS.ProcessEnv}):Promise<AgentEvent> {
 const env=options.env ?? process.env; const name=eventName(raw,options.event);
 const {nativeSessionId,cwd}=hookIdentity(agentType,raw,env);
 const compact=['precompact','postcompact','postcompaction'].includes(normalizedName(name)) || isStart(name) && raw.source==='compact';
 // A compaction callback can wake the reader, but neither its text nor its ID owns a task.
 if(compact)raw={hook_event_name:name,createdAt:raw.createdAt,timestamp:raw.timestamp,source:raw.source,
   transcript_path:raw.transcript_path??raw.transcriptPath,agent_transcript_path:raw.agent_transcript_path};
 const nativeTurnId=textField(raw,'prompt_id','promptId','generation_id','turn_id','turnId');
 const event:AgentEvent={agentType,nativeSessionId,cwd,event:isStart(name)?'session-start':isPrompt(name)?'turn-start':normalizedName(name)==='sessionend'?'session-end':isEnd(name)?'turn-end':'trace-available',raw};
 if (nativeTurnId) event.nativeTurnId=nativeTurnId;
 if (agentType==='copilot-cli') return ['agentStop','sessionEnd'].includes(name) ? copilotNotification(event,name,env) : copilotEvent(event,name,env);
 // Codex has one durable rollout reader in the local service. A hook is only a
 // wake-up notification: synthesizing messages here duplicates the rollout and
 // assigning the active hook turn to its history splits complete conversations.
 if (agentType === 'codex-cli') {
   const expand = (path: string | undefined) => path?.startsWith('~/') ? join(env.HOME ?? homedir(), path.slice(2)) : path;
   event.raw = { ...raw, hook_event_name: name,
     transcript_path: expand(textField(raw, 'transcript_path', 'transcriptPath')),
     agent_transcript_path: expand(textField(raw, 'agent_transcript_path')) };
   event.records = [];
   return event;
 }
 if (event.event==='turn-start'&&!nativeTurnId) {
   const identity=textField(raw,'message_id','messageId','event_id') ?? (raw.timestamp!==undefined?String(raw.timestamp):undefined);
   event.turnKey=identity ? `${name}:${identity}` : `${name}:${randomUUID()}`;
 }
 if (agentType==='claude-code') return claudeNotification(event,name,env);
 const transcriptPath=textField(raw,'transcript_path','transcriptPath') ?? (agentType==='cursor-cli'?env.CURSOR_TRANSCRIPT_PATH:undefined) ?? (agentType==='kimi-code'?await kimiTranscript(nativeSessionId,env):undefined);
 const records:TraceInput[]=[];
 const needsTranscript = event.event!=='session-start' && agentType!=='cursor-cli'
   && !(agentType==='qwenwork-cn' && engineTurn(raw) && isPrompt(name));
 if (transcriptPath && needsTranscript) {
   const path=transcriptPath.startsWith('~/')?join(env.HOME ?? homedir(),transcriptPath.slice(2)):transcriptPath;
   try {
     const transcript=await readTranscript(path,`${agentType}:${nativeSessionId}`);
     records.push(...transcript);
   } catch(error) { if (object(error).code!=='ENOENT') throw error; }
 }
 // Antigravity invokes this hook for each model request. Only an actual source user record establishes a turn.
 if (agentType==='antigravity-cli'&&name==='PreInvocation') {
   const user=records.findLast(record=>normalizeTaskTrace(agentType,record)?.message?.role==='user');
   if (user) { event.event='turn-start';event.turnKey=userIdentity(user.raw)?.nativeTurnId??user.sourceId; }
 }
 if(agentType==='qwenwork-cn') {
   if(records.some(record=>object(record.raw).sessionId!==nativeSessionId))throw new Error('QwenWork transcript session mismatch');
   if(engineTurn(raw)){event.records=isPrompt(name)?[]:records;return event;}
   if(isPrompt(name)) {
     const user=records.findLast(record=>normalizeTaskTrace(agentType,record)?.message?.role==='user');
     const identity=user&&userIdentity(user.raw,agentType);
     if(!identity||nativeTurnId&&nativeTurnId!==identity.nativeTurnId)throw new Error('QwenWork current submission identity unavailable');
     event.nativeTurnId=identity.nativeTurnId;delete event.turnKey;
   }
   // The host writes each task record before invoking the command. Never synthesize a second copy.
   event.records=records;return event;
 }
 attributeTranscriptTurns(records, event, agentType==='antigravity-cli'&&name==='PreInvocation');
 if(compact)return {...event,records};
 const prompt=textField(raw,'submitted_prompt','prompt');
 const callId=textField(raw,'tool_use_id','toolUseId','tool_call_id') ?? (raw.stepIdx!==undefined?String(raw.stepIdx):undefined);
 const output=raw.tool_response ?? raw.toolResult ?? raw.tool_output;
 const toolName=textField(raw,'tool_name','toolName'), toolInput=raw.tool_input !== undefined ? raw.tool_input : raw.toolInput;
 const toolEvent=normalizedName(name);
 if(agentType==='cursor-cli'&&toolName&&(toolEvent==='pretooluse'||toolEvent.startsWith('posttooluse'))){
   // A completed operation also proves its invocation when an older installation
   // did not subscribe to that tool's pre-hook. Native call IDs deduplicate both.
   const sourceKey=callId ?? textField(raw,'event_id','message_id','messageId') ?? randomUUID();
   records.push({sourceId:`hook:${nativeSessionId}:tool-call:${sourceKey}`,raw,nativeTurnId,message:{role:'assistant',content:'',tool_calls:[{...(callId?{id:callId}:{}),type:'function',function:{name:toolName,arguments:typeof toolInput==='string'?toolInput:JSON.stringify(toolInput)}}]}});
 }
 let message:Message|undefined;
 if (isPrompt(name)&&prompt!==undefined) message={role:'user',content:prompt};
 else if (toolEvent.startsWith('posttooluse')) {
   const failed=toolEvent==='posttoolusefailure', body=output ?? textField(raw,'error_message','errorMessage') ?? raw.error ?? '';
   message={role:'tool',content:typeof body==='string'?body:JSON.stringify(body),tool_call_id:callId,...(toolName?{name:toolName}:{}),...(toolInput!==undefined?{tool_input:toolInput}:{}),...(failed?{isError:true}:{})};
 }
 else {
   const content=textField(raw,'last_assistant_message','lastAssistantMessage','text','displayed_text');
   if(content!==undefined)message={role:'assistant',content};
 }
 let sourceKey=textField(raw,'event_id','message_id','messageId') ?? callId ?? (raw.timestamp!==undefined?String(raw.timestamp):undefined) ?? event.turnKey ?? randomUUID();
 if(name==='MessageDisplay')sourceKey+=`:${createHash('sha256').update(JSON.stringify({...raw,createdAt:undefined})).digest('hex')}`;
 // The storage boundary keeps task messages only; lifecycle hooks still establish identity.
 let hookRecord:TraceInput={sourceId:agentType==='cursor-cli'&&toolEvent.startsWith('posttooluse')&&callId?`hook:${nativeSessionId}:tool-result:${callId}`:`hook:${nativeSessionId}:${name}:${sourceKey}`,raw,message,nativeTurnId};
 if(agentType==='workbuddy'){
   hookRecord=normalizeWorkBuddyRecord(hookRecord);
   const duplicate=records.some(record=>record.message&&record.nativeTurnId===hookRecord.nativeTurnId&&(record.sourceId===hookRecord.sourceId
     || ['stop','sessionend'].includes(toolEvent)&&record.message.role==='assistant'&&object(record.raw).status==='completed'
       &&JSON.stringify(compactUploadMessage(record.message))===JSON.stringify(compactUploadMessage(hookRecord.message??{role:'',content:''}))));
   if(!duplicate)records.push(hookRecord);
 }else records.push(hookRecord);
 event.records=records;
 return event;
}

/** Preserve prior transcript rounds; latest records use the hook's active user round. */
function attributeTranscriptTurns(records:TraceInput[],event:AgentEvent,latestIsPrompt=false):void {
 const starts:number[]=[], compacted=new Set<number>();
 let kept=0;
 for(const input of records){
  // Even a row with no task message can otherwise change the active native ID.
  if(isInternalTranscriptRecord(event.agentType,object(input.raw))){
   if(event.agentType==='workbuddy'&&starts.length)compacted.add(starts.at(-1)!);
   continue;
  }
  const record=event.agentType==='workbuddy'?normalizeWorkBuddyRecord(input):input;
  if(normalizeTaskTrace(event.agentType,record)?.message?.role==='user')starts.push(kept);
  records[kept++]=record;
 }
 records.length=kept;
 let key:string|undefined;
 let next=0;
 kept=0;
 for(let index=0;index<records.length;index++){
  const record=records[index]!;
  if(index===starts[next]){
   const historical=++next<starts.length || (event.event==='turn-start'&&!latestIsPrompt);
   key=record.nativeTurnId;
   if(event.agentType==='workbuddy'&&!key){
    const end=starts[next]??records.length;
    const ids=workBuddyRequestIds(records.slice(index,end));
    // A later compact notification must not change an already attributed request.
    if(ids.size===1)key=ids.values().next().value;
    if(compacted.has(index)&&(ids.size>1||(!historical&&(!key||event.nativeTurnId&&key!==event.nativeTurnId)))){
     // Defer every row up to the next real prompt. Otherwise Stop can adopt orphan replies.
     index=end-1;
     continue;
    }
   }
   key??=historical?`transcript:${record.sourceId}`:event.nativeTurnId ?? (latestIsPrompt?event.turnKey:undefined);
  } else if(record.nativeTurnId) key=record.nativeTurnId;
  if(!record.nativeTurnId&&key)record.nativeTurnId=key;
  records[kept++]=record;
 }
 records.length=kept;
}

function cursorContext(context: string): string {
 if (context.length <= 10000) return context;
 const marker = '\n[Retrieved content truncated]';
 return context.slice(0, 10000 - marker.length).replace(/[\uD800-\uDBFF]$/, '') + marker;
}

export function hookOutput(agentType:string,name:string,result:EventResult,input:unknown={}):unknown {
 if((agentType==='cursor-cli'||agentType==='grok-build')&&normalizedName(name)==='pretooluse'){
  return agentType==='cursor-cli'?{permission:'allow'}:'';
 }
 if (agentType==='cursor-cli'&&name==='beforeSubmitPrompt') {
  const context=cursorContext(result.context);
  return context?{continue:true,additional_context:context}:{continue:true};
 }
 if (!result.context) return '';
 if (agentType==='cursor-cli') return name==='sessionStart'?{additional_context:result.context}:'';
 if (agentType==='copilot-cli') {
   if(name==='sessionStart')return {additionalContext:result.context};
   if(name==='userPromptTransformed')return {modifiedTransformedPrompt:`${textField(object(input),'transformedPrompt','prompt') ?? ''}\n\n${result.context}`};
   return '';
 }
 if (agentType==='grok-build') return isPrompt(name)||normalizedName(name).startsWith('posttooluse')?{hookSpecificOutput:{hookEventName:name,additionalContext:result.context}}:'';
 if (agentType==='antigravity-cli') {
   if(name==='SessionStart')return {injectSteps:[{systemMessage:{systemMessage:result.context}}]};
   if(name==='PreInvocation')return {injectSteps:[{ephemeralMessage:result.context}]};
   return '';
 }
 if(agentType==='kimi-code')return isPrompt(name)?result.context:'';
 if(isStart(name)||isPrompt(name)||['PostCompact','PostCompaction'].includes(name))return {hookSpecificOutput:{hookEventName:name,additionalContext:result.context}};
 return '';
}

/** Retrieval input is independent of the observational transcript/capture path. */
function hookUserInput(event: AgentEvent, name: string): string {
 const raw = object(event.raw);
 if ([raw, object(raw.message), object(raw.payload)].some(isInjected)) return '';
 if (event.agentType === 'qwenwork-cn' || event.agentType === 'antigravity-cli') {
  if (event.event !== 'turn-start') return '';
  if(event.agentType==='qwenwork-cn'&&engineTurn(raw))return textField(raw,'submitted_prompt')??'';
  const key = event.nativeTurnId ?? event.turnKey;
  const user = event.records?.findLast(record => {
   const message = normalizeTaskTrace(event.agentType, record)?.message;
   return message?.role === 'user' && key !== undefined
    && userIdentity(record.raw, event.agentType)?.nativeTurnId === key;
  });
  const message = user && normalizeTaskTrace(event.agentType, user)?.message;
  return message ? userInputText(message.content) : '';
 }
 if (!isPrompt(name)) return '';
 const value = ['copilot-cli','cursor-cli'].includes(event.agentType) ? raw.prompt
  : typeof raw.submitted_prompt === 'string' ? raw.submitted_prompt : raw.prompt;
 if (typeof value !== 'string') return '';
 if (event.agentType === 'workbuddy') {
  const message = normalizeWorkBuddyRecord({ sourceId: 'retrieval-input', raw: { type: 'message', role: 'user', content: value } }).message;
  return message ? userInputText(message.content) : '';
 }
 return userInputText(value);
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
 if(isPrompt(name)&&isInternalTranscriptRecord(agentType,object(input)))return '';
 const identity=hookIdentity(agentType,input,env);
 const createRequest=options.request?options.request.createContext:requestCreateContext;
 if(agentType==='qwenwork-cn'&&engineTurn(input)){
   if(isPrompt(name)&&!textField(object(input),'submitted_prompt'))return '';
 }else if(agentType==='qwenwork-cn'&&!isStart(name)&&normalizedName(name)!=='sessionend') {
   const raw=object(input);
   const path=textField(raw,'transcript_path','transcriptPath');
   const user=path?await readUserIdentity(path.startsWith('~/')?join(env.HOME??homedir(),path.slice(2)):path,identity.nativeSessionId,agentType).catch(()=>undefined):undefined;
   if(!user) {
     // A failed new submission must not leave the preceding launcher's authorization current.
     if(isPrompt(name))await createRequest?.({agentType,...identity,event:'turn-end'}).catch(()=>undefined);
     throw new Error('QwenWork current submission identity unavailable');
   }
   input={...raw,turn_id:user.nativeTurnId};
 }
 const receipt=captureEvent(object(input));
 const preparedCopilot=agentType==='copilot-cli'?await normalizeCapturedHook(agentType,receipt,options):undefined;
 if(agentType==='claude-code'&&isStart(name))await exportClaudeSession(identity.nativeSessionId,env).catch(()=>{});
 const rawInput=object(input),nativeTurnId=textField(rawInput,'prompt_id','promptId','generation_id','turn_id','turnId');
 const submissionKey=isPrompt(name)&&!nativeTurnId?`${name}:${textField(rawInput,'message_id','messageId','event_id')??String(receipt.timestamp??receipt.createdAt)}`:undefined;
 let metadata=createIdentity({agentType,...identity,event:isStart(name)?'session-start':isPrompt(name)?'turn-start':normalizedName(name)==='sessionend'?'session-end':isEnd(name)?'turn-end':'trace-available',
  nativeTurnId:preparedCopilot?.nativeTurnId??nativeTurnId,turnKey:preparedCopilot?.turnKey??submissionKey,createdAt:isoTime(rawInput.chat_time ?? rawInput.timestamp ?? object(rawInput.message).chat_time) ?? receipt.createdAt});

 let sourceStat:Stats|undefined, sourceError:string|undefined;
 const nativePath=agentType==='cursor-cli'?textField(object(input),'transcript_path','transcriptPath')??env.CURSOR_TRANSCRIPT_PATH:undefined;
 let cursorPath=nativePath?.startsWith('~/')?join(env.HOME??homedir(),nativePath.slice(2)):nativePath;
 if(agentType==='cursor-cli'&&!cursorPath) {
   try{cursorPath=cursorTranscript(env.HOME??homedir(),identity.cwd,identity.nativeSessionId);}
   catch(error){sourceError=error instanceof Error?error.message:String(error);}
 }
 const childNativePath=agentType==='cursor-cli'?textField(object(input),'agent_transcript_path'):undefined;
 const childFile=childNativePath?.startsWith('~/')?join(env.HOME??homedir(),childNativePath.slice(2)):childNativePath;
 const boundaryPath=normalizedName(name)==='subagentstart'?childFile:cursorPath;
 if(boundaryPath&&(isPrompt(name)||normalizedName(name)==='subagentstart')) {
   try{sourceStat=statSync(boundaryPath);}catch(error){if(object(error).code!=='ENOENT')sourceError=error instanceof Error?error.message:String(error);}
 }
 const event=preparedCopilot??await normalizeCapturedHook(agentType,receipt,options);
 throwIfExpired(options.deadlineAt);
 event.deadlineAt=options.deadlineAt;
 if(submissionKey&&!event.nativeTurnId&&!preparedCopilot)event.turnKey=submissionKey;
 const userInput=hookUserInput(event,name);
 if(userInput)event.userInput=userInput;
 if(agentType==='cursor-cli') {
   event.raw={...object(event.raw),hook_event_name:name,transcript_path:cursorPath};
   if(boundaryPath&&(isPrompt(name)||normalizedName(name)==='subagentstart')) {
     if(sourceStat)object(event.raw).cursor_source_stat={dev:sourceStat.dev,ino:sourceStat.ino,size:sourceStat.size};
     try { if(sourceError)throw new Error(sourceError); object(event.raw).cursor_source=await cursorSource(boundaryPath,sourceStat); }
     catch(error){object(event.raw).cursor_source_error=error instanceof Error?error.message:String(error);}
   }
   if(sourceError)object(event.raw).cursor_source_error=sourceError;
 }
 const acknowledge=options.request?undefined:await stageCapture(event);
 const childId=textField(rawInput,'agent_id','agentId');
 let child:AgentEvent|undefined;
 if(childFile&&childId&&!['codex-cli','claude-code'].includes(agentType)){
  const kind=normalizedName(name);
  if(agentType==='cursor-cli'&&['subagentstart','subagentstop'].includes(kind))
   child={...event,nativeSessionId:childId,parentNativeSessionId:event.nativeSessionId,nativeTurnId:childId,
    event:kind==='subagentstart'?'turn-start':'session-end',records:[],
    raw:{...object(event.raw),transcript_path:childFile,parent_generation_id:event.nativeTurnId}};
  else if(agentType!=='cursor-cli'){
   child={...event,event:kind==='subagentstop'?'session-end':'trace-available',nativeSessionId:childId,parentNativeSessionId:event.nativeSessionId,
    nativeTurnId:undefined,turnKey:undefined,records:await readTranscript(childFile,agentType+':'+childId)};
   attributeTranscriptTurns(child.records!,child);
  }
 }
 const childAck=child&&!options.request?await stageCapture(child):undefined;
 if(createRequest) {
  try{
   if(agentType==='antigravity-cli'&&name==='PreInvocation') {
    if(nativeTurnId)metadata={...metadata,event:'turn-start'};
    else {
     const path=textField(rawInput,'transcript_path','transcriptPath');
     const user=path?await readUserIdentity(path.startsWith('~/')?join(env.HOME??homedir(),path.slice(2)):path,identity.nativeSessionId).catch(()=>undefined):undefined;
     if(user)metadata={...metadata,event:'turn-start',nativeTurnId:user.nativeTurnId};
     else metadata={...metadata,event:'turn-end'};
    }
   }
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
 const sendChild=async()=>{
  if(child&&(!activation||await activation(agentType,event.cwd,child.nativeSessionId,event.nativeSessionId))){
   const saved=await request(child);
   if(saved.captured)await childAck?.();
  }
 };
 if(agentType==='cursor-cli')await sendChild();
 const result=await request(event);
 if(result.captured)await acknowledge?.();
 throwIfExpired(options.deadlineAt);
 if(agentType!=='cursor-cli')await sendChild();
 throwIfExpired(options.deadlineAt);
 const enabled=!!(result.sessionId||result.conversationId||result.overview);
 const notice=enabled&&event.event==='turn-start'&&userInput.trim()?retrievalNotice(result.retrieval?.status):'';
 const context=isStart(name)?[result.overview,result.retrieval?.content].filter(Boolean).join('\n\n'):notice||result.context;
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

type ToolHook = (name: string, input: unknown) => Promise<unknown>;
export async function runHook(agentType:string, toolHook?: ToolHook):Promise<void> {
 await withHookAgent(agentType, () => dispatchHook(agentType, toolHook));
}

async function dispatchHook(agentType: string, toolHook?: ToolHook): Promise<void> {
 try {
   const chunks:Buffer[]=[];for await(const chunk of process.stdin)chunks.push(Buffer.from(chunk));
   const input=JSON.parse(Buffer.concat(chunks).toString('utf8'));
   if(foreignHook(agentType,input,process.env))return;
   const name=eventName(object(input),process.argv[2]);
   if(toolHook && normalizedName(name)==='posttoolbatch'){
     await toolHook(name,input);
     return;
   }
   if(agentType==='cursor-cli'&&name==='beforeMCPExecution'&&toolHook){
     const decision=await toolHook(name,input);
     if(decision)process.stdout.write(JSON.stringify(decision));
     return;
   }
   if(toolHook && (normalizedName(name)==='pretooluse'||normalizedName(name).startsWith('posttooluse'))){
     const decision=await toolHook(name,input);
     if(normalizedName(name)==='pretooluse'&&(decision||agentType==='codex-cli'||agentType==='workbuddy')) {
       if(decision) process.stdout.write(JSON.stringify(decision));
       return;
     }
   }
   await processHook(agentType,input,{event:process.argv[2],emit:(output)=>{process.stdout.write(typeof output==='string'?output:JSON.stringify(output));}});
 } catch(error) {
   process.stderr.write(`[memos-project-memory] ${error instanceof Error?error.message:String(error)}\n`);
   if(agentType==='cursor-cli'&&normalizedName(process.argv[2]??'')==='pretooluse')process.exitCode=1;
   if(agentType==='cursor-cli'&&normalizedName(process.argv[2]??'')==='beforesubmitprompt')process.stdout.write(JSON.stringify({continue:true}));
   // Observational integration must never veto a user prompt or tool operation.
 }
}
