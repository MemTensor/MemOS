import { statSync, type Stats } from 'node:fs';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { randomUUID } from 'node:crypto';
import { cursorSource, cursorTranscript } from './source.ts';
import type { AgentEvent } from '../types.ts';
import { object, textField, hookErrorMessage } from '../_shared/transcript.ts';
import { toolHook } from '../_shared/tool-hook.ts';

export function cursorHook(event:AgentEvent,name:string) {
 const raw=object(event.raw),id=textField(raw,'tool_use_id');
 if(name==='afterShellExecution'){
  // Transport evidence to the generation receipt, never a second tool result.
  if(id&&event.nativeTurnId&&typeof raw.output==='string'&&raw.output){
   event.records!.push({sourceId:`shell:${id}`,nativeTurnId:event.nativeTurnId,raw,
    message:{role:'tool',tool_call_id:id,content:raw.output}});
  }
  return true;
 }
 if(name==='postToolUseFailure'&&raw.is_interrupt===true&&id&&event.nativeTurnId){
  toolHook(event,'PostToolUseFailure',raw);
  const result=event.records!.at(-1)?.message;
  if(result?.role==='tool')result.status='interrupted';
  return true;
 }
 const toolEvent=name.replace(/_/g,'').toLowerCase();
 const {nativeTurnId,nativeSessionId,records=[]}=event;
 const callId=textField(raw,'tool_use_id','toolUseId','tool_call_id');
 const toolName=textField(raw,'tool_name','toolName'),toolInput=raw.tool_input!==undefined?raw.tool_input:raw.toolInput;
 if(toolName&&(toolEvent==='pretooluse'||toolEvent.startsWith('posttooluse'))){
   // A completed operation also proves its invocation when an older installation
   // did not subscribe to that tool's pre-hook. Native call IDs deduplicate both.
   const sourceKey=callId ?? textField(raw,'event_id','message_id','messageId') ?? randomUUID();
   records.push({sourceId:`hook:${nativeSessionId}:tool-call:${sourceKey}`,raw,nativeTurnId,message:{role:'assistant',content:'',tool_calls:[{...(callId?{id:callId}:{}),type:'function',function:{name:toolName,arguments:typeof toolInput==='string'?toolInput:JSON.stringify(toolInput)}}]}});
 }
}

export function cursorResultId(name:string,callId:string|undefined) {
 if(name.startsWith('posttooluse')&&callId)return 'tool-result:'+callId;
}

function cursorContext(context: string): string {
 if (context.length <= 10000) return context;
 const marker = '\n[Retrieved content truncated]';
 return context.slice(0, 10000 - marker.length).replace(/[\uD800-\uDBFF]$/, '') + marker;
}

export function cursorOutput(name:string, context:string) {
 if(name.replace(/_/g,'').toLowerCase()==='pretooluse')return {permission:'allow'};
 if(name==='beforeSubmitPrompt')return context?{continue:true,additional_context:cursorContext(context)}:{continue:true};
 return context&&name==='sessionStart'?{additional_context:context}:'';
}

export function cursorHookError(name:string) {
 const event=name.replace(/_/g,'').toLowerCase();
 if(event==='pretooluse')process.exitCode=1;
 if(event==='beforesubmitprompt')process.stdout.write(JSON.stringify({continue:true}));
}

export async function cursorSourceEvent(event:AgentEvent,name:string,env:NodeJS.ProcessEnv):Promise<AgentEvent|undefined> {
 const rawInput=object(event.raw),kind=name.replace(/_/g,'').toLowerCase();
 let sourceStat:Stats|undefined, sourceError:string|undefined;
 const nativePath=textField(rawInput,'transcript_path','transcriptPath')??env.CURSOR_TRANSCRIPT_PATH;
 let cursorPath=nativePath?.startsWith('~/')?join(env.HOME??homedir(),nativePath.slice(2)):nativePath;
 if(!cursorPath) {
   try{cursorPath=cursorTranscript(env.HOME??homedir(),event.cwd,event.nativeSessionId);}
   catch(error){sourceError=hookErrorMessage(error);}
 }
 const childNativePath=textField(rawInput,'agent_transcript_path');
 const childFile=childNativePath?.startsWith('~/')?join(env.HOME??homedir(),childNativePath.slice(2)):childNativePath;
 const boundaryPath=kind==='subagentstart'?childFile:cursorPath;
 event.raw={...rawInput,hook_event_name:name,transcript_path:cursorPath};
 if(boundaryPath&&(event.event==='turn-start'||kind==='subagentstart')) {
   try{sourceStat=statSync(boundaryPath);}catch(error){if(object(error).code!=='ENOENT')sourceError=hookErrorMessage(error);}
   if(sourceStat)object(event.raw).cursor_source_stat={dev:sourceStat.dev,ino:sourceStat.ino,size:sourceStat.size};
   try { if(sourceError)throw new Error(sourceError); object(event.raw).cursor_source=await cursorSource(boundaryPath,sourceStat); }
   catch(error){object(event.raw).cursor_source_error=hookErrorMessage(error);}
 }
 if(sourceError)object(event.raw).cursor_source_error=sourceError;
 const childId=textField(rawInput,'agent_id','agentId');
 if(childFile&&childId&&!event.parentNativeSessionId&&['subagentstart','subagentstop'].includes(kind)){
   return {...event,nativeSessionId:childId,parentNativeSessionId:event.nativeSessionId,nativeTurnId:childId,
    event:kind==='subagentstart'?'turn-start':'session-end',records:[],
    raw:{...object(event.raw),transcript_path:childFile,parent_generation_id:event.nativeTurnId}};
 }
}

export function cursorSession(raw:Record<string,unknown>) {
 return textField(raw,'conversation_id','session_id');
}

export function cursorProjectFile(path:string) {
 return path.includes('/.cursor/projects/');
}

export function cursorBoundary(name:string) {
 if(name==='beforesubmitprompt')return 'turn-start';
}
